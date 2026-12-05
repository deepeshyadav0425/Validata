"""
Claim Extraction & Verification Engine.
Extracts factual claims, identifies testable assertions, and generates targeted fact-checking search links.
"""

import re
import urllib.parse
import xml.etree.ElementTree as ET
from functools import lru_cache
import requests
from backend.config import TRUSTED_DOMAINS
from backend.analyzers.source_analyzer import extract_clean_domain


_STOP_WORDS = {
    "the", "a", "an", "and", "or", "in", "on", "at", "to", "for", "of",
    "with", "by", "is", "are", "was", "were", "it", "this", "that", "from",
    "as", "be", "has", "have", "had", "will", "not", "but", "they", "their",
    "what", "when", "where", "who", "how", "why", "about", "into", "over",
}

_DEBUNK_KEYWORDS = (
    "fact check", "fact-check", "debunk", "hoax", "false claim",
    "misleading", "fake news", "not true", "fabricated", "scam alert"
)


def _extract_keywords(text: str) -> set:
    words = re.findall(r"[a-zA-Z0-9]{3,}", (text or "").lower())
    return {w for w in words if w not in _STOP_WORDS}


@lru_cache(maxsize=128)
def cross_reference_news(query_text: str, timeout: float = 2.5) -> dict:
    """
    Cross-reference a headline or claim against live Google News RSS feeds.
    100% free, zero API keys required. Fails gracefully if offline.
    """
    cleaned = re.sub(r"\s+", " ", (query_text or "")).strip()
    if len(cleaned) < 12:
        return {"available": False, "matches": [], "trusted_corroborations": 0, "debunk_signals": 0}

    # Build a concise keyword query (up to 12 meaningful tokens)
    tokens = [w for w in re.findall(r"[A-Za-z0-9'-]+", cleaned) if len(w) > 2][:12]
    if len(tokens) < 3:
        return {"available": False, "matches": [], "trusted_corroborations": 0, "debunk_signals": 0}

    search_query = " ".join(tokens)
    encoded_q = urllib.parse.quote_plus(search_query)
    rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=en-US&gl=US&ceid=US:en"

    try:
        resp = requests.get(
            rss_url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; ValidataBot/1.0)"},
            timeout=timeout,
        )
        if resp.status_code != 200 or len(resp.content) > 512 * 1024:
            return {"available": False, "matches": [], "trusted_corroborations": 0, "debunk_signals": 0}

        root = ET.fromstring(resp.content)
        items = root.findall("./channel/item")[:6]
        query_kw = _extract_keywords(search_query)

        matches = []
        trusted_outlets = []
        debunk_signals = 0

        for item in items:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            src_elem = item.find("source")
            src_name = (src_elem.text or "").strip() if src_elem is not None and src_elem.text else ""
            src_url = (src_elem.get("url") or "").strip() if src_elem is not None else ""

            if not title or not link.startswith(("http://", "https://")):
                continue

            title_kw = _extract_keywords(title)
            overlap = len(query_kw & title_kw)
            # Require at least 2 meaningful keyword matches to reduce noise
            if overlap < 2:
                continue

            domain = extract_clean_domain(src_url) if src_url else ""
            is_trusted = any(
                domain == td or domain.endswith("." + td)
                for td in TRUSTED_DOMAINS
            ) if domain else False

            title_lower = title.lower()
            is_debunk = any(kw in title_lower for kw in _DEBUNK_KEYWORDS)
            if is_debunk:
                debunk_signals += 1

            if is_trusted and not is_debunk and src_name and src_name not in trusted_outlets:
                trusted_outlets.append(src_name)

            matches.append({
                "title": title,
                "source": src_name or domain or "News Source",
                "source_url": src_url,
                "article_url": link,
                "is_trusted_outlet": is_trusted,
                "is_debunk": is_debunk,
                "published": pub_date,
            })

        return {
            "available": True,
            "query": search_query,
            "matches": matches[:5],
            "trusted_corroborations": len(trusted_outlets),
            "trusted_outlet_names": trusted_outlets,
            "debunk_signals": debunk_signals,
        }
    except Exception:
        return {"available": False, "matches": [], "trusted_corroborations": 0, "debunk_signals": 0}


def split_into_sentences(text: str) -> list:
    """Split text into sentences cleanly."""
    sentences = re.split(r'(?<=[.!?])\s+', text.strip())
    return [s.strip() for s in sentences if len(s.strip()) > 15]


def extract_claims(headline: str, body: str) -> list:
    """
    Extract key factual assertions and generate fact-checking search links.
    Returns:
        list of dicts: [
            {
                "claim_text": str,
                "type": "Headline Claim" | "Factual Assertion" | "Quote / Statement",
                "google_factcheck_url": str,
                "news_search_url": str,
                "verification_tip": str
            }
        ]
    """
    claims = []

    # 1. Headline is always primary claim
    if headline and len(headline.strip()) > 10:
        encoded_h = urllib.parse.quote_plus(headline.strip())
        claims.append({
            "claim_text": headline.strip(),
            "type": "Primary Headline Claim",
            "google_factcheck_url": f"https://toolbox.google.com/factcheck/explorer/search/listresults?query={encoded_h}",
            "news_search_url": f"https://www.google.com/search?q={encoded_h}&tbm=nws",
            "verification_tip": "Check if major international news wire services (Reuters, AP, BBC) report this same headline."
        })

    # 2. Extract notable sentences from body
    sentences = split_into_sentences(body)
    claim_indicators = [
        r"\b(announced|claimed|discovered|invented|proved|revealed|warned|died|killed|signed|passed|voted|arrested|banned)\b",
        r"\b(\d+ percent|\$\d+|\bmillion\b|\bbillion\b)\b",
        r"\b(confirmed that|found that|stated that|shows that)\b"
    ]

    selected_sentences = []
    for s in sentences:
        for ind in claim_indicators:
            if re.search(ind, s, re.IGNORECASE):
                if s not in selected_sentences and len(s) < 220:
                    selected_sentences.append(s)
                break
        if len(selected_sentences) >= 4:
            break

    for s in selected_sentences:
        encoded_s = urllib.parse.quote_plus(s[:100])
        claims.append({
            "claim_text": s,
            "type": "Key Factual Assertion",
            "google_factcheck_url": f"https://toolbox.google.com/factcheck/explorer/search/listresults?query={encoded_s}",
            "news_search_url": f"https://www.google.com/search?q={encoded_s}&tbm=nws",
            "verification_tip": "Cross-reference with primary government records, regulatory filings, or scientific publications."
        })

    return claims
