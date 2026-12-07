import sys

from bs4 import BeautifulSoup
from feed_generators.util.utils import (
    absolute_url,
    deserialize_entries,
    load_cache,
    merge_entries,
    parse_date,
    parse_full_reset_flag,
    save_cache,
    save_rss_feed,
    setup_feed_links,
    setup_logging,
    setup_selenium_driver,
    sort_posts_for_feed,
    stable_fallback_date,
)
from feedgen.feed import FeedGenerator
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

logger = setup_logging()

FEED_NAME = "xainews"
BLOG_URL = "https://x.ai/news"


def fetch_news_content(url=BLOG_URL):
    """Fetch the fully loaded HTML content of xAI's news page using Selenium.

    The xAI news page is JS-rendered, so a simple HTTP request returns an empty
    shell. We need Selenium to wait for the content to load.
    """
    driver = None
    try:
        logger.info(f"Fetching content from URL: {url}")
        driver = setup_selenium_driver()
        driver.get(url)

        # Wait for news articles to load
        try:
            WebDriverWait(driver, 20).until(EC.presence_of_element_located((By.CSS_SELECTOR, "a[href*='/news/']")))
            logger.info("News articles loaded successfully")
        except Exception:
            logger.warning("Could not confirm articles loaded, proceeding anyway...")

        html_content = driver.page_source
        logger.info("Successfully fetched HTML content")
        return html_content

    except Exception as e:
        logger.error(f"Error fetching content: {e}")
        raise
    finally:
        if driver:
            driver.quit()


def find_card(anchor):
    """Return the element holding a post's metadata for a given news link.

    "Previous posts" rows are a single <a> wrapping category, <time> and
    title. Featured/grid cards are an <article>/<li> where the <a> is only a
    "Read post" button and the heading/<time> are siblings of it.
    """
    if anchor.find("time"):
        return anchor
    for parent in anchor.parents:
        if parent.name in ("article", "li"):
            return parent if parent.find("time") else None
        if parent.name in ("ul", "ol", "main", "body"):
            return None
    return None


def extract_title(card, anchor):
    """Featured/grid cards carry an <h2>; list rows have a plain title <span>."""
    heading = card.find(["h1", "h2", "h3", "h4"])
    if heading:
        return heading.get_text(" ", strip=True)
    for span in anchor.find_all("span", recursive=False):
        if span.find("time") or span.get("aria-hidden") == "true":
            continue
        text = span.get_text(" ", strip=True)
        if text:
            return text
    return None


def extract_category(time_elem):
    """The category label ("Product", "Company", ...) sits just before the <time>."""
    node = time_elem
    while node is not None and node.name not in ("a", "li", "article"):
        prev = node.find_previous_sibling()
        if prev is not None:
            text = prev.get_text(strip=True)
            if text:
                return text
        node = node.parent
    return "News"


def extract_articles(soup):
    """Extract article information from the parsed HTML.

    Each post links to /news/<slug>. The release timeline links (data-track
    "news.timeline.*") duplicate real posts with model-name titles and
    month-only dates, so they're skipped.
    """
    articles = []
    seen_links = set()

    cards = soup.select('a[href*="/news/"]')
    logger.info(f"Found {len(cards)} potential article links")

    for anchor in cards:
        try:
            if anchor.get("data-track", "").startswith("news.timeline"):
                continue

            href = anchor.get("href", "")
            link = absolute_url(href, "https://x.ai")
            if not href or link.rstrip("/").endswith("/news") or link in seen_links:
                continue

            card = find_card(anchor)
            if card is None:
                logger.debug(f"Could not locate card for link: {link}")
                continue

            title = extract_title(card, anchor)
            if not title or len(title) < 2:
                logger.debug(f"Could not extract title for link: {link}")
                continue

            seen_links.add(link)

            time_elem = card.find("time")
            date_text = time_elem.get("datetime") or time_elem.get_text(strip=True)
            date = parse_date(date_text, fallback_id=link) if date_text else stable_fallback_date(link)

            # /api/art/... images are generated decorative patterns, not covers
            thumbnail = None
            for img in card.find_all("img", src=True):
                if not img["src"].startswith("/api/art/"):
                    thumbnail = absolute_url(img["src"], "https://x.ai")
                    break

            articles.append(
                {
                    "title": title,
                    "link": link,
                    "date": date,
                    "category": extract_category(time_elem),
                    "description": title,
                    "thumbnail": thumbnail,
                }
            )
            logger.debug(f"Extracted article: {title} ({date})")

        except Exception as e:
            logger.warning(f"Error parsing article card: {e!s}")
            continue

    logger.info(f"Successfully parsed {len(articles)} articles")
    return articles


def parse_news_html(html_content):
    """Parse the news HTML content and extract article information."""
    try:
        soup = BeautifulSoup(html_content, "html.parser")
        return extract_articles(soup)
    except Exception as e:
        logger.error(f"Error parsing HTML content: {e!s}")
        raise


def generate_rss_feed(articles):
    """Generate RSS feed from news articles."""
    fg = FeedGenerator()
    fg.load_extension("media")
    fg.title("xAI News")
    fg.description("Latest news and updates from xAI")
    fg.language("en")

    fg.author({"name": "xAI"})
    fg.subtitle("Latest updates from xAI")
    setup_feed_links(fg, blog_url=BLOG_URL, feed_name=FEED_NAME)

    # Sort articles for correct feed order (newest first in output)
    articles_sorted = sort_posts_for_feed(articles, date_field="date")

    for article in articles_sorted:
        fe = fg.add_entry()
        fe.title(article["title"])
        fe.description(article["description"])
        fe.link(href=article["link"])
        fe.published(article["date"])
        fe.category(term=article["category"])
        fe.id(article["link"])
        if article.get("thumbnail"):
            fe.media.content([{"url": article["thumbnail"], "medium": "image"}])
            fe.media.thumbnail([{"url": article["thumbnail"]}])

    logger.info("Successfully generated RSS feed")
    return fg


def main(full_reset=False):
    """Main function to generate RSS feed from xAI's news page.

    Args:
        full_reset: If True, ignore cache and fetch fresh.
                   If False, merge with cached articles.
    """
    try:
        cache = load_cache(FEED_NAME)
        cached_articles = deserialize_entries(cache.get("entries", []))

        if full_reset or not cached_articles:
            mode = "full reset" if full_reset else "no cache exists"
            logger.info(f"Running full fetch ({mode})")
        else:
            logger.info("Running incremental update")

        # Fetch news content using Selenium (xAI is JS-rendered)
        html_content = fetch_news_content()

        # Parse articles from HTML
        new_articles = parse_news_html(html_content)

        if not new_articles:
            # The news page always lists posts, so zero parsed means the markup
            # changed -- fail loudly instead of silently re-serving the cache.
            logger.error("No articles parsed from the news page. Check the HTML structure.")
            return False

        # Merge with cache or use fresh articles
        if cached_articles and not full_reset:
            articles = merge_entries(new_articles, cached_articles)
        else:
            articles = new_articles

        # Save to cache
        save_cache(FEED_NAME, articles)

        # Generate and save RSS feed
        feed = generate_rss_feed(articles)
        save_rss_feed(feed, FEED_NAME)

        logger.info(f"Successfully generated RSS feed with {len(articles)} articles")
        return True

    except Exception as e:
        logger.error(f"Failed to generate RSS feed: {e!s}")
        return False


if __name__ == "__main__":
    sys.exit(0 if main(full_reset=parse_full_reset_flag("Generate xAI News RSS feed")) else 1)
