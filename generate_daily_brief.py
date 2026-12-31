#!/usr/bin/env python3
"""
設計、治理日報 — 每日自動生成腳本
核心原則：「先爬後寫」— RSS 爬取真實文章 → HTTP 驗證 → og:image 擷取 → LLM 白話摘要 → 填入模板
LLM 絕對不碰任何 URL。所有連結來自 RSS feed。
"""
import os
import re
import sys
import glob
import json
import html
import hashlib
import time
import argparse
import traceback
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, urljoin

# === 路徑設定 ===
WORKSPACE_DIR = os.path.dirname(os.path.abspath(__file__))
BRIEFS_DIR = os.path.join(WORKSPACE_DIR, 'briefs')
INDEX_PATH = os.path.join(WORKSPACE_DIR, 'index.html')
TEMPLATE_PATH = os.path.join(WORKSPACE_DIR, 'templates', 'brief_template.html')
AUDIT_DIR = os.path.join(WORKSPACE_DIR, 'audit')

# === HTTP 設定 ===
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9,zh-TW;q=0.8',
}

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

# === RSS 來源設定 ===
# 每個 feed 包含: url, category ('design' | 'gov'), source_name
TW_GOV_QUERY = urllib.parse.quote('數位治理 OR AI治理 OR 智慧城市 -香港 -北都 -港府 when:7d')
US_GOV_QUERY = urllib.parse.quote('"AI governance" OR "digital governance" OR "tech policy" when:7d')
EU_GOV_QUERY = urllib.parse.quote('"AI governance" OR "digital governance" OR "tech policy" OR "EU AI Act" when:7d')
JP_GOV_QUERY = urllib.parse.quote('デジタルガバナンス OR AIガバナンス OR スマートシティ when:7d')

RSS_FEEDS = [
    # 🎨 設計類
    {
        'url': 'https://uxdesign.cc/feed',
        'category': 'design',
        'region': 'none',
        'source_name': 'UX Collective',
    },
    {
        'url': 'https://www.creativeboom.com/feed/',
        'category': 'design',
        'region': 'none',
        'source_name': 'Creative Boom',
    },
    {
        'url': 'https://abduzeedo.com/rss.xml',
        'category': 'design',
        'region': 'none',
        'source_name': 'Abduzeedo',
    },
    {
        'url': 'https://tympanus.net/codrops/feed/',
        'category': 'design',
        'region': 'none',
        'source_name': 'Codrops',
    },
    {
        'url': 'https://www.smashingmagazine.com/feed/',
        'category': 'design',
        'region': 'none',
        'source_name': 'Smashing Magazine',
    },
    {
        'url': 'https://www.japandesign.ne.jp/feed/',
        'category': 'design',
        'region': 'jp',
        'source_name': 'JDN (Japan Design Net)',
    },
    {
        'url': 'https://www.axismag.jp/feed',
        'category': 'design',
        'region': 'jp',
        'source_name': 'AXIS Web',
    },
    # 🏛️ 治理類
    {
        'url': f'https://news.google.com/rss/search?q={TW_GOV_QUERY}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant',
        'category': 'gov',
        'region': 'tw',
        'source_name': 'Google News (TW)',
    },
    {
        'url': f'https://news.google.com/rss/search?q={US_GOV_QUERY}&hl=en-US&gl=US&ceid=US:en',
        'category': 'gov',
        'region': 'us',
        'source_name': 'Google News (US)',
    },
    {
        'url': f'https://news.google.com/rss/search?q={EU_GOV_QUERY}&hl=en-GB&gl=GB&ceid=GB:en',
        'category': 'gov',
        'region': 'eu',
        'source_name': 'Google News (EU)',
    },
    {
        'url': f'https://news.google.com/rss/search?q={JP_GOV_QUERY}&hl=ja&gl=JP&ceid=JP:ja',
        'category': 'gov',
        'region': 'jp',
        'source_name': 'Google News (JP)',
    },
    {
        'url': 'https://www.govtech.com/rss.rss',
        'category': 'gov',
        'region': 'insight',
        'source_name': 'GovTech',
    },
    {
        'url': 'https://statescoop.com/feed/',
        'category': 'gov',
        'region': 'insight',
        'source_name': 'StateScoop',
    }
]

# === 文章數量設定 ===
TARGET_DESIGN_ARTICLES = 5
TARGET_GOV_ARTICLES = 5
MAX_ARTICLE_AGE_DAYS = 7  # 只收最近 7 天的文章

# 治理類排除純公關稿與內容農場來源
GOV_SOURCE_BLACKLIST = [
    'pr times', 'indexbox', 'dream news', '@press', 'valuepress', 'prwire',
]


# ──────────────────────────────────────────────
# 1. RSS 爬取模組
# ──────────────────────────────────────────────

def fetch_url(url, timeout=12, retries=2):
    """安全的 HTTP GET，優先使用 requests 並支援重試，回傳 (status_code, content_bytes) 或 (None, None)"""
    for attempt in range(retries + 1):
        if HAS_REQUESTS:
            try:
                resp = requests.get(url, headers=HEADERS, timeout=timeout, allow_redirects=True)
                return resp.status_code, resp.content
            except Exception as e:
                if attempt == retries:
                    print(f"  ⚠ Requests fetch error for {url}: {e}")
        else:
            try:
                # 確保 URL 路徑與參數安全編碼
                parsed = urlparse(url)
                safe_path = urllib.parse.quote(parsed.path)
                safe_query = urllib.parse.quote(parsed.query, safe='=&?+')
                safe_url = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, safe_path, parsed.params, safe_query, parsed.fragment))
                
                req = urllib.request.Request(safe_url, headers=HEADERS)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.getcode(), resp.read()
            except urllib.error.HTTPError as e:
                if attempt == retries:
                    print(f"  ⚠ HTTP {e.code} for {url}")
                    return e.code, None
            except Exception as e:
                if attempt == retries:
                    print(f"  ⚠ Fetch error for {url}: {e}")
                    return None, None


def parse_rss_feed(feed_url, source_name, category, region):
    """解析 RSS/Atom feed，回傳文章列表"""
    print(f"📡 Fetching feed: {source_name} ({feed_url[:80]}...)")
    status, content = fetch_url(feed_url, timeout=15)
    if status != 200 or content is None:
        print(f"  ❌ Feed unavailable (status={status})")
        return []

    articles = []
    try:
        # 移除 XML namespace 以簡化解析
        content_str = content.decode('utf-8', errors='ignore')
        # Strip namespaces for easier parsing
        content_str = re.sub(r'\sxmlns[^"]*"[^"]*"', '', content_str)
        content_str = re.sub(r'<(/?)(\w+):', r'<\1', content_str)

        root = ET.fromstring(content_str)

        # 嘗試 RSS 2.0 格式
        items = root.findall('.//item')
        if not items:
            # 嘗試 Atom 格式
            items = root.findall('.//entry')

        cutoff_date = datetime.now(timezone.utc) - timedelta(days=MAX_ARTICLE_AGE_DAYS)

        for item in items:
            article = extract_article_from_item(item, source_name, category, region, cutoff_date)
            if article:
                articles.append(article)

    except ET.ParseError as e:
        print(f"  ❌ XML parse error: {e}")
    except Exception as e:
        print(f"  ❌ Unexpected error parsing feed: {e}")
        traceback.print_exc()

    print(f"  ✅ Found {len(articles)} recent articles from {source_name}")
    return articles


def extract_article_from_item(item, source_name, category, region, cutoff_date):
    """從 RSS item 中提取文章資訊"""
    # 嘗試從 Google News 取得真實媒體名稱
    real_source_el = item.find('source')
    if real_source_el is not None and real_source_el.text:
        source_name = html.unescape(real_source_el.text.strip())
        
    # 強制過濾治理類公關稿與內容農場來源
    if category == 'gov' and any(b in source_name.lower() for b in GOV_SOURCE_BLACKLIST):
        return None

    # 取得標題
    title_el = item.find('title')
    if title_el is None or not title_el.text:
        return None
    title = html.unescape(title_el.text.strip())

    # 強制過濾 TW 配額中的港澳新聞
    if region == 'tw':
        hk_keywords = ['香港', '澳門', '紫荊', 'TVB', '信報', '星洲', '大公報', '文匯報', '東網', 'HKET']
        if any(kw in title for kw in hk_keywords) or any(kw in source_name for kw in hk_keywords):
            return None

    # 取得連結
    link = None
    link_el = item.find('link')
    if link_el is not None:
        link = link_el.text if link_el.text else link_el.get('href')
    if not link:
        # Atom format
        for l in item.findall('link'):
            href = l.get('href')
            if href:
                link = href
                break
    if not link:
        return None
    link = link.strip()

    # 取得發布日期
    pub_date = None
    for date_tag in ['pubDate', 'published', 'updated', 'date']:
        date_el = item.find(date_tag)
        if date_el is not None and date_el.text:
            pub_date = parse_date(date_el.text.strip())
            break

    # 若有日期，檢查是否在有效期限內
    if pub_date and pub_date < cutoff_date:
        return None

    # 取得描述/摘要
    description = ''
    for desc_tag in ['description', 'summary', 'content', 'encoded']:
        desc_el = item.find(desc_tag)
        if desc_el is not None and desc_el.text:
            # 去除 HTML 標籤，取純文字
            raw = desc_el.text
            description = re.sub(r'<[^>]+>', '', raw).strip()
            description = html.unescape(description)
            # 限制長度
            if len(description) > 500:
                description = description[:497] + '...'
            break

    # 嘗試從 description HTML 中抓圖片
    image_from_desc = None
    for desc_tag in ['description', 'summary', 'content', 'encoded']:
        desc_el = item.find(desc_tag)
        if desc_el is not None and desc_el.text:
            img_match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', desc_el.text)
            if img_match:
                image_from_desc = img_match.group(1)
            break

    # 嘗試 media:content 或 enclosure 取圖
    image_from_media = None
    for media_tag in ['thumbnail', 'content']:
        media_el = item.find(media_tag)
        if media_el is not None:
            url_attr = media_el.get('url')
            if url_attr and any(ext in url_attr.lower() for ext in ['.jpg', '.jpeg', '.png', '.webp', '.gif']):
                image_from_media = url_attr
                break
    enclosure = item.find('enclosure')
    if enclosure is not None and not image_from_media:
        enc_type = enclosure.get('type', '')
        if 'image' in enc_type:
            image_from_media = enclosure.get('url')

    return {
        'title': title,
        'url': link,
        'source': source_name,
        'category': category,
        'region': region,
        'pub_date': pub_date.isoformat() if pub_date else None,
        'description': description,
        'image_from_feed': image_from_media or image_from_desc,
        'og_image': None,  # 稍後由 fetch_og_image 填入
        'body_excerpt': '',
        'verified': False,
    }


def parse_date(date_str):
    """嘗試解析多種日期格式"""
    formats = [
        '%a, %d %b %Y %H:%M:%S %z',    # RFC 822: Sun, 27 Jul 2026 08:00:00 +0000
        '%a, %d %b %Y %H:%M:%S %Z',    # Sun, 27 Jul 2026 08:00:00 GMT
        '%Y-%m-%dT%H:%M:%S%z',          # ISO 8601: 2026-07-27T08:00:00+00:00
        '%Y-%m-%dT%H:%M:%SZ',           # ISO 8601 UTC: 2026-07-27T08:00:00Z
        '%Y-%m-%d %H:%M:%S',            # 2026-07-27 08:00:00
        '%Y-%m-%d',                      # 2026-07-27
    ]
    for fmt in formats:
        try:
            dt = datetime.strptime(date_str, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            continue
    # 最後嘗試：去除多餘空格與括號內容
    cleaned = re.sub(r'\s*\(.*?\)\s*', '', date_str).strip()
    for fmt in formats:
        try:
            dt = datetime.strptime(cleaned, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            continue
    return None


# ──────────────────────────────────────────────
# 2. HTTP 驗證 & og:image 擷取模組
# ──────────────────────────────────────────────

def extract_body_excerpt(page_html, max_chars=1200):
    """從文章 HTML 中萃取正文摘錄，提供給 LLM 更充實的分析上下文"""
    if not page_html:
        return ''

    cleaned = re.sub(
        r'<(script|style|noscript|nav|header|footer|aside|svg|form)\b[^>]*>.*?</\1>',
        ' ',
        page_html,
        flags=re.DOTALL | re.IGNORECASE,
    )

    body_block = None
    for tag in ('article', 'main'):
        m = re.search(rf'<{tag}\b[^>]*>(.*?)</{tag}>', cleaned, flags=re.DOTALL | re.IGNORECASE)
        if m and len(m.group(1)) > 200:
            body_block = m.group(1)
            break

    target_html = body_block if body_block else cleaned
    paragraphs = re.findall(r'<p\b[^>]*>(.*?)</p>', target_html, flags=re.DOTALL | re.IGNORECASE)
    if paragraphs:
        text = ' '.join(re.sub(r'<[^>]+>', ' ', p) for p in paragraphs)
    else:
        text = re.sub(r'<[^>]+>', ' ', target_html)

    text = html.unescape(text)
    text = re.sub(r'\s+', ' ', text).strip()
    if len(text) > max_chars:
        text = text[:max_chars - 3].rstrip() + '...'
    return text


def verify_and_enrich_article(article):
    """驗證文章 URL 可達 + 擷取 og:image 與正文摘錄"""
    url = article['url']
    print(f"  🔗 Verifying: {url[:80]}...")

    status, content = fetch_url(url, timeout=8)
    if status != 200 or content is None:
        print(f"    ❌ HTTP {status}")
        return False

    try:
        page_html = content.decode('utf-8', errors='ignore')
    except Exception:
        page_html = ''

    # 檢查是否為真正的 404 頁面（有些網站回傳 200 但內容是 404）
    lower_html = page_html[:3000].lower()
    if 'page not found' in lower_html or '404 error' in lower_html or 'does not exist' in lower_html:
        print(f"    ❌ Soft 404 detected")
        return False

    # 擷取 og:image
    og_match = re.search(
        r'<meta\s+(?:property|name)=["\']og:image["\']\s+content=["\']([^"\']+)["\']',
        page_html, re.IGNORECASE
    )
    if not og_match:
        og_match = re.search(
            r'<meta\s+content=["\']([^"\']+)["\']\s+(?:property|name)=["\']og:image["\']',
            page_html, re.IGNORECASE
        )
    if og_match:
        og_url = og_match.group(1)
        # 處理相對路徑
        if og_url.startswith('//'):
            og_url = 'https:' + og_url
        elif og_url.startswith('/'):
            parsed = urlparse(url)
            og_url = f"{parsed.scheme}://{parsed.netloc}{og_url}"
        article['og_image'] = og_url
        print(f"    🖼️  og:image found")

    # 擷取正文摘錄
    article['body_excerpt'] = extract_body_excerpt(page_html)

    # 嘗試取得真實頁面標題做比對
    title_match = re.search(r'<title[^>]*>([^<]+)</title>', page_html, re.IGNORECASE)
    if title_match:
        page_title = html.unescape(title_match.group(1).strip())
        article['page_title'] = page_title

    article['verified'] = True
    print(f"    ✅ Verified OK")
    return True


# ──────────────────────────────────────────────
# 3. 文章篩選與排序
# ──────────────────────────────────────────────

def is_junk_design_article(article):
    """設計類垃圾/業配文章過濾器"""
    bad_words = ['review', 'buying guide', 'deal', 'discount', 'headphones', 'earbuds', 'power station', 'laptop', 'hands-on', 'save', 'off', 'amazon prime']
    text = (article['title'] + " " + article['url']).lower()
    return any(bw in text for bw in bad_words)


def get_previously_used_urls(recent_issues=5, exclude_date=None):
    """從最近幾期日報 HTML 中萃取已使用的 URL，避免跨期重複（不綁定天數，適配隔日或任意出報頻率）"""
    used_urls = set()
    try:
        pattern = os.path.join(BRIEFS_DIR, 'morning_brief_*.html')
        files = sorted(glob.glob(pattern), reverse=True)
        if exclude_date:
            exclude_name = f'morning_brief_{exclude_date}.html'
            files = [f for f in files if os.path.basename(f) != exclude_name]

        for filepath in files[:recent_issues]:
            with open(filepath, 'r', encoding='utf-8') as f:
                content = f.read()
                matches = re.findall(r'<div class="item-title">\s*<a href="([^"]+)"', content)
                used_urls.update(matches)
    except Exception as e:
        print(f"⚠ Error reading previous briefs for deduplication: {e}")
    return used_urls


def select_verification_candidates(all_articles, past_urls):
    """先依時間與區域配額初篩候選文章，避免對 360+ 篇全部進行 HTTP 驗證"""
    def sort_key(a):
        return a['pub_date'] if a.get('pub_date') else '0000'

    design_pool = [
        a for a in all_articles
        if a['category'] == 'design' and a['url'] not in past_urls and not is_junk_design_article(a)
    ]
    gov_pool = [
        a for a in all_articles
        if a['category'] == 'gov' and a['url'] not in past_urls
    ]

    design_jp = sorted([a for a in design_pool if a.get('region') == 'jp'], key=sort_key, reverse=True)[:15]
    design_other = sorted([a for a in design_pool if a.get('region') != 'jp'], key=sort_key, reverse=True)[:20]

    candidates = []
    seen_urls = set()

    def add_items(items):
        for item in items:
            if item['url'] not in seen_urls:
                seen_urls.add(item['url'])
                candidates.append(item)

    add_items(design_jp)
    add_items(design_other)

    for region in ('tw', 'eu', 'us', 'jp', 'insight'):
        bucket = sorted([a for a in gov_pool if a.get('region') == region], key=sort_key, reverse=True)[:10]
        add_items(bucket)

    return candidates


def verify_articles_concurrently(articles, max_workers=10):
    """使用執行緒池並發驗證候選文章"""
    if not articles:
        return
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(verify_and_enrich_article, a) for a in articles]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                print(f"  ⚠ Verification worker error: {e}")


def select_articles(all_articles, date_str=None):
    """從所有已驗證的文章中，選出最終要用的 5 設計 + 5 治理"""
    # 取得最近幾期已經用過的 URL
    past_urls = get_previously_used_urls(recent_issues=5, exclude_date=date_str)

    design = [a for a in all_articles if a['category'] == 'design' and a['verified'] and a['url'] not in past_urls]
    gov = [a for a in all_articles if a['category'] == 'gov' and a['verified'] and a['url'] not in past_urls]

    design = [a for a in design if not is_junk_design_article(a)]

    # 按日期排序（最新在前），無日期的放最後
    def sort_key(a):
        if a['pub_date']:
            return a['pub_date']
        return '0000'
    design.sort(key=sort_key, reverse=True)
    gov.sort(key=sort_key, reverse=True)

    # 去重：同一個 domain 最多取 5 篇
    design = dedupe_by_domain(design, max_per_domain=5)
    gov = dedupe_by_domain(gov, max_per_domain=5)

    # 1.5. 設計配額制: 2 JP, 其餘歐美
    design_jp = [a for a in design if a.get('region') == 'jp']
    design_other = [a for a in design if a.get('region') != 'jp']

    selected_design = []
    selected_design.extend(design_jp[:2])
    design_jp = design_jp[2:]

    remaining_design = design_other + design_jp
    used_design_urls = {a['url'] for a in selected_design}
    # 把剩下的照順序加進來
    for a in remaining_design:
        if len(selected_design) >= TARGET_DESIGN_ARTICLES:
            break
        if a['url'] not in used_design_urls:
            selected_design.append(a)
            used_design_urls.add(a['url'])

    # 2. 治理配額制: 1 TW, 1 EU, 1 NA, 1 JP, 1 Insight
    gov_tw = [a for a in gov if a.get('region') == 'tw']
    gov_eu = [a for a in gov if a.get('region') == 'eu']
    gov_us = [a for a in gov if a.get('region') == 'us']
    gov_jp = [a for a in gov if a.get('region') == 'jp']
    gov_insight = [a for a in gov if a.get('region') == 'insight']

    selected_gov = []
    if gov_tw: selected_gov.append(gov_tw.pop(0))
    if gov_eu: selected_gov.append(gov_eu.pop(0))
    if gov_us: selected_gov.append(gov_us.pop(0))
    if gov_jp: selected_gov.append(gov_jp.pop(0))
    if gov_insight: selected_gov.append(gov_insight.pop(0))

    # 如果不足 5 篇，從剩餘的裡面補足
    remaining = gov_tw + gov_eu + gov_us + gov_jp + gov_insight
    used_urls = {a['url'] for a in selected_gov + remaining}
    other_gov = [a for a in gov if a['url'] not in used_urls]
    remaining.extend(other_gov)
    
    while len(selected_gov) < TARGET_GOV_ARTICLES and remaining:
        selected_gov.append(remaining.pop(0))

    # 兜底保護機制：若經過跨日去重後文章不足，自動從所有已驗證文章中補足，確保版塊絕不空白
    if len(selected_design) < TARGET_DESIGN_ARTICLES:
        all_design_verified = [a for a in all_articles if a['category'] == 'design' and a['verified'] and not is_junk_design_article(a)]
        all_design_verified.sort(key=sort_key, reverse=True)
        for a in all_design_verified:
            if len(selected_design) >= TARGET_DESIGN_ARTICLES:
                break
            if a['url'] not in {x['url'] for x in selected_design}:
                selected_design.append(a)

    if len(selected_gov) < TARGET_GOV_ARTICLES:
        all_gov_verified = [a for a in all_articles if a['category'] == 'gov' and a['verified']]
        all_gov_verified.sort(key=sort_key, reverse=True)
        for a in all_gov_verified:
            if len(selected_gov) >= TARGET_GOV_ARTICLES:
                break
            if a['url'] not in {x['url'] for x in selected_gov}:
                selected_gov.append(a)

    print(f"\n📊 Final selection: {len(selected_design)} design + {len(selected_gov)} governance articles")
    return selected_design, selected_gov


def dedupe_by_domain(articles, max_per_domain=2):
    """同一個 domain (或真實來源) 最多取 max_per_domain 篇"""
    domain_count = {}
    result = []
    for a in articles:
        domain = urlparse(a['url']).netloc
        if 'news.google.com' in domain:
            domain = a.get('source', domain)
        domain_count[domain] = domain_count.get(domain, 0) + 1
        if domain_count[domain] <= max_per_domain:
            result.append(a)
    return result


# ──────────────────────────────────────────────
# 4. LLM 摘要模組 (Gemini API)
# ──────────────────────────────────────────────

def generate_summaries_with_gemini(design_articles, gov_articles, date_str):
    """使用 google-genai SDK 呼叫 Gemini Helium（支援 3.8 / 3.7 / 3.6 / 2.0 Flash 備援）產出摘要"""
    api_key = os.environ.get('GEMINI_API_KEY', '')
    if not api_key:
        print("⚠ GEMINI_API_KEY not set, using fallback (article descriptions only)")
        return generate_fallback_summaries(design_articles, gov_articles, date_str)

    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=api_key)
    except ImportError:
        print("⚠ google-genai not installed, using fallback")
        return generate_fallback_summaries(design_articles, gov_articles, date_str)
    except Exception as e:
        print(f"⚠ Gemini init error: {e}, using fallback")
        return generate_fallback_summaries(design_articles, gov_articles, date_str)

    # 組建文章清單給 LLM（優先提供正文摘錄，讓洞見更有深度）
    articles_text = ""
    all_articles = design_articles + gov_articles
    for i, a in enumerate(all_articles, 1):
        cat_label = "設計" if a['category'] == 'design' else "治理"
        articles_text += f"\n--- 第{i}則 [{cat_label}] ---\n"
        articles_text += f"標題: {a['title']}\n"
        articles_text += f"來源: {a['source']}\n"
        articles_text += f"網址: {a['url']}\n"
        body_excerpt = a.get('body_excerpt', '')
        desc = a.get('description', '')
        excerpt = body_excerpt[:1000] if len(body_excerpt) > len(desc) else desc[:500]
        if excerpt:
            articles_text += f"原文摘錄: {excerpt}\n"

    prompt = f"""你是一位懂設計、懂治理又超會聊天的「視覺美學與社會創新日報」總編輯。
今天是 {date_str}。

以下是今天從 RSS 爬取到的 {len(all_articles)} 篇真實文章，請你為每篇寫出：
1. 一個「摘要綜整的短標題 (short_title)」（繁中，約 15-25 字），讓讀者光看這個標題就能掌握該文章的精髓與洞見，而不是原文章的無聊標題。
2. 一段繁體中文「洞見摘要」（擴充至 120-220 字，約3-4句話）。【絕對禁止單純翻譯或流水帳總結！】你必須一針見血地指出『這件事背後的趨勢意義』、『讀者看完能得到什麼啟發 (Why it matters)』，給出充實的論述與分析。要像跟朋友聊天一樣自然好讀，嚴禁公文體。
3. 一句英文摘要（50-80字，可以較平實地總結）。

另外請產出：
4. 一個今日大標題（繁中，20-35字，反映今天最具代表性的 2-3 個議題關鍵字）
5. 三句「今日重點速覽」快訊（繁中，每句 15-25 字，用白話講今天最重要的三件事的「洞見」）
6. 一句每日格言（英文原文 + 繁中翻譯 + 作者，主題跟設計趨勢或治理創新相關。請確保【極高多樣性】，絕對避免重複出現 Steve Jobs, John Maeda 等常見名言，請改從歷史學家、哲學家、當代設計師或社會學家中挑選較冷門但深刻的金句）

【文體與洞見要求】
- 洞見至上：不要告訴我「這篇文章說了什麼」，告訴我「這為什麼重要」、「它代表了什麼趨勢」。
- 白話、通俗、精闢、好閱讀：像咖啡時間跟懂行的朋友交流觀點。
- 嚴禁「貫徹」「實施嚴格規範」「責任可追溯性」等公文套話。
- 嚴禁學術論文腔。

【輸出格式】嚴格用以下 JSON 格式回傳，不要加任何其他文字：
{{
  "headline": "今日大標題文字",
  "flash_news": ["快訊1", "快訊2", "快訊3"],
  "quote_en": "英文格言",
  "quote_zh": "繁中格言翻譯",
  "quote_author": "格言作者",
  "articles": [
    {{"index": 1, "short_title": "摘要綜整的短標題", "summary_zh": "繁中洞見摘要", "summary_en": "English summary"}},
    ...
  ]
}}

以下是今天的文章：
{articles_text}
"""

    # 嘗試順序：Gemini Helium -> Gemini 3.8 Flash -> Gemini 3.7 Flash -> Gemini 3.6 Flash -> Gemini 2.0 Flash
    candidate_models = [
        ('gemini-helium', 'Gemini Helium', 'LOW'),
        ('gemini-3.8-flash', 'Gemini 3.8 Flash', None),
        ('gemini-3.7-flash', 'Gemini 3.7 Flash', None),
        ('gemini-3.6-flash', 'Gemini 3.6 Flash', None),
        ('gemini-2.0-flash', 'Gemini 2.0 Flash', None),
    ]

    for model_id, model_display_name, thinking_level in candidate_models:
        for attempt in range(3):
            response_text = ""
            try:
                print(f"🤖 Trying LLM model: {model_display_name} ({model_id}) [嘗試 {attempt + 1}/3]...")
                config_kwargs = {'response_mime_type': 'application/json'}
                if thinking_level:
                    config_kwargs['thinking_config'] = types.ThinkingConfig(thinking_level=thinking_level)
                response = client.models.generate_content(
                    model=model_id,
                    contents=prompt,
                    config=types.GenerateContentConfig(**config_kwargs),
                )
                response_text = (response.text or '').strip()
                # 移除可能的 markdown code block
                response_text = re.sub(r'^```(?:json)?\s*', '', response_text)
                response_text = re.sub(r'\s*```$', '', response_text)
                # 提取最外層完整 JSON 物件，避免前綴或後綴多餘字符
                json_match = re.search(r'(\{[\s\S]*\})', response_text)
                if json_match:
                    response_text = json_match.group(1)
                result = json.loads(response_text)
                result['_model_display_name'] = model_display_name
                print(f"✅ Gemini summaries generated successfully using {model_display_name}")
                return result
            except json.JSONDecodeError as e:
                print(f"⚠ JSON parse error from {model_display_name} (嘗試 {attempt + 1}): {e}")
                print(f"  Response text: {response_text[:200]}...")
                if attempt < 2:
                    time.sleep(2)
                    continue
            except Exception as e:
                print(f"⚠ API error with {model_display_name} (嘗試 {attempt + 1}): {e}")
                if attempt < 2:
                    time.sleep(3 * (attempt + 1))
                    continue

    print("⚠ All Gemini models failed, falling back to local description extraction")
    return generate_fallback_summaries(design_articles, gov_articles, date_str)


def generate_fallback_summaries(design_articles, gov_articles, date_str):
    """無 LLM 時的備用摘要方案：直接用文章的 description"""
    all_articles = design_articles + gov_articles
    articles_summaries = []
    for i, a in enumerate(all_articles, 1):
        desc = a.get('description', '') or a['title']
        articles_summaries.append({
            'index': i,
            'summary_zh': desc[:100] if desc else a['title'],
            'summary_en': a['title'],
        })

    # 從文章標題組合大標題
    keywords = []
    for a in all_articles[:3]:
        words = a['title'].split()[:3]
        keywords.append(' '.join(words))
    headline = f"今日設計與治理精選 · {date_str}"

    return {
        'headline': headline,
        'flash_news': [
            a['title'][:40] for a in all_articles[:3]
        ],
        'quote_en': '"Design is not just what it looks like and feels like. Design is how it works."',
        'quote_zh': '「設計不只是外表和感覺，設計是讓東西好用。」',
        'quote_author': 'Steve Jobs',
        'articles': articles_summaries,
        '_model_display_name': 'Fallback (No LLM)',
    }


# ──────────────────────────────────────────────
# 5. HTML 生成模組
# ──────────────────────────────────────────────

def generate_brief_html(design_articles, gov_articles, summaries, date_str):
    """讀取模板，填入真實資料，產出完整 HTML"""
    if not os.path.exists(TEMPLATE_PATH):
        print(f"❌ Template not found: {TEMPLATE_PATH}")
        sys.exit(1)

    with open(TEMPLATE_PATH, 'r', encoding='utf-8') as f:
        template = f.read()

    # 基本欄位替換
    now = datetime.now(timezone(timedelta(hours=8)))
    model_name = summaries.get('_model_display_name', 'Gemini Helium')
    replacements = {
        '{{DATE_STRING}}': date_str,
        '{{HEADLINE}}': html.escape(summaries.get('headline', f'每日設計與治理簡報 · {date_str}')),
        '{{QUOTE_EN}}': html.escape(summaries.get('quote_en', '')),
        '{{QUOTE_ZH}}': html.escape(summaries.get('quote_zh', '')),
        '{{QUOTE_AUTHOR}}': html.escape(summaries.get('quote_author', '')),
        '{{GENERATED_MODEL}}': f'RSS + {model_name}',
        '{{GENERATION_TIMESTAMP}}': now.strftime('%Y-%m-%d %H:%M:%S (UTC+8)'),
        '{{CALM_LINE}}': '以下為今日從全球設計與治理媒體 RSS 即時爬取、驗證並摘要的文章。',
    }

    for placeholder, value in replacements.items():
        template = template.replace(placeholder, value)

    # 快訊區塊
    flash_items = summaries.get('flash_news', [])
    flash_html = ''
    for item_text in flash_items:
        flash_html += f'        <li class="flash-item">{html.escape(item_text)}</li>\n'
    template = template.replace('{{FLASH_NEWS_ITEMS}}', flash_html)

    # 文章內容區塊
    content_html = build_content_sections(design_articles, gov_articles, summaries)
    template = template.replace('{{CONTENT_SECTIONS}}', content_html)

    return template


def build_content_sections(design_articles, gov_articles, summaries):
    """建立兩個分類的文章列表 HTML"""
    articles_data = summaries.get('articles', [])

    def get_summary(index):
        for a in articles_data:
            if a.get('index') == index:
                return a
        return None

    sections_html = ''

    # 設計區塊
    sections_html += '    <div class="list-block">\n'
    sections_html += '      <div class="section-heading">🎨 設計趨勢、視覺美學與 UI/UX · Design, Aesthetics & UX</div>\n'
    sections_html += '      <div class="item-grid">\n'
    for i, article in enumerate(design_articles):
        idx = i + 1
        summary = get_summary(idx) or {}
        sections_html += build_article_item(article, idx, summary)
    sections_html += '      </div>\n'
    sections_html += '    </div>\n\n'

    # 治理區塊
    sections_html += '    <div class="list-block">\n'
    sections_html += '      <div class="section-heading">🏛️ 公共治理、社會創新與數位政府 · Governance, Civic Innovation & Digital Gov</div>\n'
    sections_html += '      <div class="item-grid">\n'
    for i, article in enumerate(gov_articles):
        idx = len(design_articles) + i + 1
        summary = get_summary(idx) or {}
        sections_html += build_article_item(article, i + 1, summary)
    sections_html += '      </div>\n'
    sections_html += '    </div>\n'

    return sections_html


def build_article_item(article, num, summary):
    """建立單篇文章的 HTML"""
    # 優先使用 LLM 產出的短標題，若無則用原標題
    original_title = html.escape(article['title'])
    display_title = html.escape(summary.get('short_title', article['title']))
    
    url = html.escape(article['url'])
    source = html.escape(article['source'])
    summary_zh = html.escape(summary.get('summary_zh', article.get('description', '')[:100]))
    summary_en = html.escape(summary.get('summary_en', article['title']))

    # 決定配圖：優先用 og:image，其次用 feed 中的圖
    image_url = article.get('og_image') or article.get('image_from_feed')
    
    # 阻擋 Google News 的預設追蹤圖片或低畫質縮圖
    if image_url and ('lh3.googleusercontent.com' in image_url or 'gstatic.com' in image_url):
        image_url = None


    item_html = f'''        <div class="item">
          <div class="item-num">{num:02d}</div>
          <div class="item-body">
            <div class="item-title"><a href="{url}" target="_blank" rel="noopener">{display_title}</a></div>
            <div class="item-original-title" style="font-size: 0.85rem; color: #888; margin-bottom: 8px;">{original_title}</div>
'''

    if image_url:
        img_url_escaped = html.escape(image_url)
        item_html += f'            <img class="item-image" src="{img_url_escaped}" alt="{original_title}" loading="lazy" onerror="this.style.display=\'none\'">\n'

    item_html += f'''            <div class="item-sentence lang-zh-only">{summary_zh} <span class="src">— {source}</span></div>
            <div class="item-sentence-en lang-en-only">{summary_en} <span class="src">— {source}</span></div>
          </div>
        </div>
'''
    return item_html


# ──────────────────────────────────────────────
# 6. Index 歸檔更新模組
# ──────────────────────────────────────────────

def update_index_archive():
    """掃描 briefs/ 目錄，更新 index.html 的歸檔卡片"""
    if not os.path.exists(BRIEFS_DIR):
        os.makedirs(BRIEFS_DIR, exist_ok=True)

    pattern = os.path.join(BRIEFS_DIR, "morning_brief_*.html")
    files = sorted(glob.glob(pattern), reverse=True)

    ref_dir = os.path.join(WORKSPACE_DIR, "參考")
    ref_pattern = os.path.join(ref_dir, "morning_brief_*.html")
    ref_files = glob.glob(ref_pattern) if os.path.exists(ref_dir) else []

    all_cards = []

    for filepath in files:
        filename = os.path.basename(filepath)
        match = re.search(r'morning_brief_(\d{4}-\d{2}-\d{2})\.html', filename)
        if match:
            date_str = match.group(1)
            title = "每日設計與治理簡報"
            try:
                with open(filepath, 'r', encoding='utf-8') as f:
                    content = f.read(50000)  # 擴大讀取範圍以涵蓋 CSS 後的 body 內容
                    h_match = re.search(r'<div class="headline">(.*?)</div>', content, re.DOTALL)
                    if h_match:
                        raw_title = re.sub('<[^<]+?>', '', h_match.group(1)).strip()
                        raw_title = re.sub(r'^早安\s*\w+，?', '', raw_title).strip()
                        if raw_title:
                            title = raw_title
            except Exception as e:
                print(f"  ⚠ Error reading {filepath}: {e}")

            all_cards.append({
                'rel_path': f'briefs/{filename}',
                'date_str': date_str,
                'title': title[:55] + ('...' if len(title) > 55 else ''),
                'tags': ['設計美學', '公共治理', 'RSS即時']
            })

    for filepath in ref_files:
        filename = os.path.basename(filepath)
        match = re.search(r'morning_brief_(\d{4}-\d{2}-\d{2})\.html', filename)
        if match:
            date_str = match.group(1)
            all_cards.append({
                'rel_path': f'參考/{filename}',
                'date_str': date_str,
                'title': '參考樣例',
                'tags': ['參考範例']
            })

    all_cards.sort(key=lambda x: x['date_str'], reverse=True)

    cards_html = ""
    for card in all_cards:
        tags_html = "".join([f'<span class="tag">{t}</span>' for t in card['tags']])
        cards_html += f"""
      <a href="{card['rel_path']}" class="brief-card">
        <div>
          <div class="card-date">{card['date_str']}</div>
          <div class="card-title">{card['title']}</div>
        </div>
        <div class="card-tags">
          {tags_html}
        </div>
      </a>"""

    if os.path.exists(INDEX_PATH):
        with open(INDEX_PATH, 'r', encoding='utf-8') as f:
            index_content = f.read()

        replacement = f"<!-- BRIEF_CARDS_START -->{cards_html}\n<!-- BRIEF_CARDS_END -->"
        new_index = re.sub(
            r'<!-- BRIEF_CARDS_START -->.*?<!-- BRIEF_CARDS_END -->',
            replacement,
            index_content,
            flags=re.DOTALL
        )
        with open(INDEX_PATH, 'w', encoding='utf-8') as f:
            f.write(new_index)
        print("✅ Updated index.html archive cards")
    else:
        print("⚠ index.html not found, skipping archive update")


# ──────────────────────────────────────────────
# 7. 審計紀錄模組
# ──────────────────────────────────────────────

def write_audit_log(design_articles, gov_articles, all_raw_articles, date_str, model_name=None):
    """產出精簡版 audit JSON，記錄來源統計與最終入選文章（避免儲存數百篇未入選原始資料造成倉庫膨脹）"""
    os.makedirs(AUDIT_DIR, exist_ok=True)
    source_stats = {}
    for a in all_raw_articles:
        key = f"{a['category']}/{a.get('region') or 'none'}/{a['source']}"
        if key not in source_stats:
            source_stats[key] = {'raw': 0, 'verified': 0, 'og_image': 0}
        source_stats[key]['raw'] += 1
        if a['verified']:
            source_stats[key]['verified'] += 1
        if a.get('og_image'):
            source_stats[key]['og_image'] += 1

    audit = {
        'date': date_str,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'model_used': model_name,
        'total_raw_articles': len(all_raw_articles),
        'total_verified': sum(1 for a in all_raw_articles if a['verified']),
        'total_failed': sum(1 for a in all_raw_articles if not a['verified']),
        'selected_design': len(design_articles),
        'selected_gov': len(gov_articles),
        'source_stats': source_stats,
        'selected_articles': [
            {
                'title': a['title'],
                'url': a['url'],
                'source': a['source'],
                'category': a['category'],
                'region': a.get('region'),
                'has_og_image': bool(a.get('og_image')),
                'has_body_excerpt': bool(a.get('body_excerpt')),
                'pub_date': a.get('pub_date'),
            }
            for a in (design_articles + gov_articles)
        ],
    }
    audit_path = os.path.join(AUDIT_DIR, f'audit_{date_str}.json')
    with open(audit_path, 'w', encoding='utf-8') as f:
        json.dump(audit, f, ensure_ascii=False, indent=2)
    print(f"📋 Audit log written: {audit_path}")


# ──────────────────────────────────────────────
# 8. 主程式
# ──────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="設計與治理日報 · 每日自動生成")
    parser.add_argument('--update-index-only', action='store_true',
                        help="僅更新 index.html 歸檔卡片，不生成新日報")
    parser.add_argument('--date', type=str, default=None,
                        help="指定日期 (YYYY-MM-DD)，預設為今天")
    parser.add_argument('--skip-gemini', action='store_true',
                        help="跳過 Gemini 摘要，使用文章自帶描述")
    parser.add_argument('--force', action='store_true',
                        help="若今日日報已存在，仍強制重新生成")
    args = parser.parse_args()

    if args.update_index_only:
        update_index_archive()
        return

    # 決定日期
    tw_tz = timezone(timedelta(hours=8))
    if args.date:
        date_str = args.date
    else:
        date_str = datetime.now(tw_tz).strftime('%Y-%m-%d')

    # 冪等性防重複檢查：若今日日報已存在且未指定 --force，跳過生成避免覆寫較佳的模型版本或消耗 API 配額
    brief_path = os.path.join(BRIEFS_DIR, f'morning_brief_{date_str}.html')
    if os.path.exists(brief_path) and not args.force:
        print(f"ℹ️ 今日日報已存在 ({brief_path})，跳過重複生成。")
        print("🔄 正在同步更新 index.html 歸檔卡片...")
        update_index_archive()
        print("✅ 日報歸檔同步完成！")
        return

    print(f"\n{'='*60}")
    print(f"  設計與治理日報 · {date_str}")
    print(f"{'='*60}\n")

    # Step 1: 爬取所有 RSS feeds
    print("=" * 40)
    print("STEP 1: 爬取 RSS Feeds")
    print("=" * 40)
    all_articles = []
    for feed in RSS_FEEDS:
        articles = parse_rss_feed(feed['url'], feed['source_name'], feed['category'], feed.get('region', 'none'))
        all_articles.extend(articles)

    if not all_articles:
        print("❌ 未能從任何 RSS 來源爬取到文章，程序終止")
        sys.exit(1)

    print(f"\n📊 Total raw articles from RSS: {len(all_articles)}")

    # Step 2: 初篩候選文章並並發 HTTP 驗證 + og:image + 正文擷取
    print("\n" + "=" * 40)
    print("STEP 2: 候選初篩 + 並發 HTTP 驗證")
    print("=" * 40)
    past_urls = get_previously_used_urls(recent_issues=5, exclude_date=date_str)
    candidates = select_verification_candidates(all_articles, past_urls)
    print(f"🎯 Pre-selected {len(candidates)}/{len(all_articles)} candidates for verification")
    verify_articles_concurrently(candidates, max_workers=10)

    # 若初步驗證後某分類不足目標篇數，再並發補驗該分類剩餘文章
    verified_design = [a for a in candidates if a['category'] == 'design' and a['verified']]
    verified_gov = [a for a in candidates if a['category'] == 'gov' and a['verified']]
    candidate_urls = {a['url'] for a in candidates}
    fallback_pool = []
    if len(verified_design) < TARGET_DESIGN_ARTICLES:
        fallback_pool.extend([
            a for a in all_articles
            if a['category'] == 'design' and a['url'] not in candidate_urls and not is_junk_design_article(a)
        ][:20])
    if len(verified_gov) < TARGET_GOV_ARTICLES:
        fallback_pool.extend([
            a for a in all_articles
            if a['category'] == 'gov' and a['url'] not in candidate_urls
        ][:20])
    if fallback_pool:
        print(f"🔄 Verifying {len(fallback_pool)} fallback candidates...")
        verify_articles_concurrently(fallback_pool, max_workers=10)

    verified_count = sum(1 for a in all_articles if a['verified'])
    print(f"\n📊 Verified: {verified_count}/{len(candidates) + len(fallback_pool)} checked (out of {len(all_articles)} raw)")

    # Step 3: 選出最終文章
    print("\n" + "=" * 40)
    print("STEP 3: 篩選最終文章")
    print("=" * 40)
    design_articles, gov_articles = select_articles(all_articles, date_str=date_str)

    if len(design_articles) == 0 and len(gov_articles) == 0:
        print("❌ 篩選後無可用文章，程序終止")
        sys.exit(1)

    # Step 4: LLM 摘要
    print("\n" + "=" * 40)
    print("STEP 4: 產出摘要")
    print("=" * 40)
    if args.skip_gemini:
        summaries = generate_fallback_summaries(design_articles, gov_articles, date_str)
    else:
        summaries = generate_summaries_with_gemini(design_articles, gov_articles, date_str)

    # Step 5: 生成 HTML
    print("\n" + "=" * 40)
    print("STEP 5: 生成 HTML")
    print("=" * 40)
    brief_html = generate_brief_html(design_articles, gov_articles, summaries, date_str)
    os.makedirs(BRIEFS_DIR, exist_ok=True)
    brief_path = os.path.join(BRIEFS_DIR, f'morning_brief_{date_str}.html')
    with open(brief_path, 'w', encoding='utf-8') as f:
        f.write(brief_html)
    print(f"✅ Brief generated: {brief_path}")

    # Step 6: 更新 index.html
    print("\n" + "=" * 40)
    print("STEP 6: 更新 index.html")
    print("=" * 40)
    update_index_archive()

    # Step 7: 審計紀錄
    print("\n" + "=" * 40)
    print("STEP 7: 審計紀錄")
    print("=" * 40)
    model_used = summaries.get('_model_display_name', 'Unknown')
    write_audit_log(design_articles, gov_articles, all_articles, date_str, model_used)

    # 最終摘要
    print(f"\n{'='*60}")
    print(f"  ✅ 日報生成完成！")
    print(f"  📄 {brief_path}")
    print(f"  📊 設計 {len(design_articles)} 篇 + 治理 {len(gov_articles)} 篇")
    print(f"  🖼️  含 og:image {sum(1 for a in design_articles + gov_articles if a.get('og_image'))} 篇")
    print(f"{'='*60}\n")


if __name__ == '__main__':
    main()
