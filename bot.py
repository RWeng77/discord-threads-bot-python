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

# Matches threads.net and threads.com post URLs, including optional query parameters.
THREADS_REGEX = re.compile(
    r'https?://(www\.)?threads\.(net|com)/@[^\s/]+/post/[a-zA-Z0-9_\-]+(\?[^\s]*)?'
)

GOTO_TIMEOUT_MS = 8000
META_WAIT_TIMEOUT_MS = 1500
VIDEO_DOWNLOAD_LIMIT = 8 * 1024 * 1024  # 8 MB — Discord attachment limit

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


async def ensure_browser():
    """
    Returns the shared Chromium browser instance, launching it if necessary.
    Automatically relaunches if the previous instance has disconnected.
    """
    global _playwright, _browser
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

    const getBestSrc = (img) => {
        if (img.srcset) {
            const candidates = img.srcset.split(',')
                .map(s => { const p = s.trim().split(/\\s+/); return { url: p[0], w: parseInt(p[1]) || 0 }; })
                .filter(c => c.url.startsWith('http'))
                .sort((a, b) => b.w - a.w);
            if (candidates.length > 0) return candidates[0].url;
        }
        return img.currentSrc || img.src || img.getAttribute('src') || null;
    };

    const viewportHeight = window.innerHeight;
    const container = document.querySelector('article') || document.body;
    const candidateImages = Array.from(container.querySelectorAll('img')).filter(img => {
        const rect = img.getBoundingClientRect();
        if (rect.top >= viewportHeight) return false;
        const src = getBestSrc(img);
        return src && rect.width >= 160 && rect.height >= 160;
    });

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
        images: candidateImages.map(getBestSrc).filter(Boolean),
        videoCount: Math.max(
            candidateVideos.length,
            videoPlayerMarkers.length > 0 ? 1 : 0,
        ),
        metaTagCount: document.head.querySelectorAll('meta').length,
    };
}
"""

_RETRY_JS = """
() => {
    const getMeta = (attribute, name) => {
        const el = document.head.querySelector(`meta[${attribute}="${name}"]`);
        return el?.getAttribute('content')?.trim() || null;
    };
    return {
        video:
            getMeta('property', 'og:video') ||
            getMeta('property', 'og:video:url') ||
            null,
    };
}
"""


async def scrape_threads(url: str) -> dict:
    """
    Navigates to a Threads post URL using a headless Chromium browser,
    extracts post metadata (author, description, images, video), and
    intercepts the underlying MP4 CDN request if present.

    Strategy:
      1. Wait for domcontentloaded (fast initial parse).
      2. Race a networkidle state against a fixed timeout to allow
         React to populate Open Graph meta tags without blocking indefinitely.
      3. If a video element is detected but no URL is resolved, perform
         one additional wait-and-retry cycle.
    """
    b = await ensure_browser()
    context = await b.new_context(user_agent=USER_AGENT)

    intercepted_video_url = None

    async def handle_mp4(route):
        nonlocal intercepted_video_url
        if not intercepted_video_url:
            intercepted_video_url = route.request.url
            print(f'[threads] MP4 intercepted: {intercepted_video_url[:80]}...')
        await route.abort()

    # Intercept MP4 requests to capture the CDN URL without downloading the asset.
    await context.route('**/*.mp4**', handle_mp4)

    # Block non-essential resources to reduce page load time.
    await context.route(
        re.compile(r'\.(png|jpg|jpeg|gif|webp|svg|woff2?|ttf|otf|css)(\?.*)?$', re.IGNORECASE),
        lambda route, _req: route.abort(),
    )

    page = await context.new_page()
    try:
        await page.goto(url, wait_until='domcontentloaded', timeout=GOTO_TIMEOUT_MS)

        # Allow additional time for React to hydrate and inject Open Graph meta tags.
        try:
            await asyncio.wait_for(
                page.wait_for_load_state('networkidle'),
                timeout=META_WAIT_TIMEOUT_MS / 1000,
            )
        except (asyncio.TimeoutError, Exception):
            pass

        metadata: dict = await page.evaluate(_SCRAPE_JS)

        # If a video is present in the DOM but no URL has been resolved yet,
        # perform one additional read after a short delay.
        if (
            not metadata.get('video')
            and metadata.get('videoCount', 0) > 0
            and not intercepted_video_url
        ):
            print('[threads] Video element detected without URL; retrying after 1500ms')
            await asyncio.sleep(1.5)
            retry_meta: dict = await page.evaluate(_RETRY_JS)
            if retry_meta.get('video'):
                metadata['video'] = retry_meta['video']

        # Resolve final video URL: prefer meta tag source, then fall back to intercepted CDN URL.
        metadata['finalVideoUrl'] = metadata.get('video') or intercepted_video_url or None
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
        print('[bot] Browser launched successfully')
    except Exception as e:
        print(f'[bot] Failed to launch browser: {e}')


@client.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    match = THREADS_REGEX.search(message.content)
    if not match:
        return

    original_url = match.group(0)

    # Strip query parameters and normalize domain to www.threads.net.
    target_url = re.sub(r'\?.*$', '', original_url)
    target_url = re.sub(r'(www\.)?threads\.(net|com)', 'www.threads.net', target_url)

    # Suppress Discord's native link unfurl to avoid duplicate previews.
    me = message.guild.me if message.guild else None
    if me and message.channel.permissions_for(me).manage_messages:
        async def suppress():
            await asyncio.sleep(1.5)
            try:
                await message.suppress_embeds(True)
            except Exception:
                pass
        asyncio.create_task(suppress())

    reaction = None
    try:
        reaction = await message.add_reaction('\u23f3')
    except Exception:
        pass

    try:
        print(f'[threads] Scraping: {target_url}')
        data = await scrape_threads(target_url)
        print(
            f'[threads] Result: author={data.get("author")}, '
            f'videoCount={data.get("videoCount")}, '
            f'hasVideo={bool(data.get("finalVideoUrl"))}, '
            f'imageCount={len(data.get("images", []))}'
        )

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

        # Embed the post image only when no video is present, to avoid layout conflicts.
        images: list = data.get('images') or []
        first_image = images[0] if images else data.get('image')
        if first_image and not data.get('finalVideoUrl'):
            embed.set_image(url=first_image)

        # Locate or create a Webhook for this channel to send the preview
        # under the original author's display name and avatar.
        webhook = None
        if message.guild:
            try:
                webhooks = await message.channel.webhooks()
                webhook = next(
                    (w for w in webhooks if w.user and w.user.id == client.user.id),
                    None,
                )
                if not webhook:
                    avatar_bytes = await client.user.display_avatar.read()
                    webhook = await message.channel.create_webhook(
                        name='Threads Preview',
                        avatar=avatar_bytes,
                    )
            except Exception as e:
                print(f'[bot] Failed to create or fetch webhook: {e}')

        # Replace the original URL with the clean canonical URL.
        # Wrapping in angle brackets prevents Discord from generating a second unfurl.
        final_content = message.content.replace(original_url, f'<{target_url}>').strip()

        # Download the video and attach it as a file so Discord renders a native video player.
        files: list[discord.File] = []
        if data.get('finalVideoUrl'):
            try:
                async with httpx.AsyncClient(follow_redirects=True, timeout=30) as http:
                    resp = await http.get(data['finalVideoUrl'])
                    content_length = int(resp.headers.get('content-length', 0))
                    if resp.is_success and content_length <= VIDEO_DOWNLOAD_LIMIT:
                        files.append(
                            discord.File(io.BytesIO(resp.content), filename='threads_video.mp4')
                        )
                        print(f'[threads] Video attached ({len(resp.content) // 1024} KB)')
                    else:
                        # Exceeds the upload limit; fall back to a hyperlink.
                        print(f'[threads] Video exceeds limit ({content_length} bytes); falling back to link')
                        final_content += f'\n[View video]({data["finalVideoUrl"]})'
            except Exception as e:
                print(f'[threads] Video download failed: {e}')
                final_content += f'\n[View video]({data["finalVideoUrl"]})'

        send_kwargs = dict(
            content=final_content or None,
            embeds=[embed],
            files=files,
        )

        if webhook:
            # Send via Webhook to impersonate the original message author.
            member = message.guild.get_member(message.author.id)
            display_name = member.display_name if member else message.author.name
            await webhook.send(
                **send_kwargs,
                username=display_name,
                avatar_url=message.author.display_avatar.url,
            )
            await message.delete()
        else:
            # Fall back to a standard bot reply if Webhook access is unavailable.
            await message.reply(**send_kwargs, mention_author=False)

    except Exception as err:
        print(f'[bot] Scrape failed: {err}')
        try:
            await message.reply(content=target_url, mention_author=False)
        except Exception:
            pass
    finally:
        if reaction:
            try:
                await message.remove_reaction('\u23f3', client.user)
            except Exception:
                pass


# ============================================================
# Entry point
# ============================================================

async def main():
    async with client:
        await client.start(os.environ['DISCORD_TOKEN'])


if __name__ == '__main__':
    asyncio.run(main())
