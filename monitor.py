import html
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urljoin

import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

STATE_FILE = Path("seen.json")
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}

# Words that belong to navigation menus rather than real notices
IGNORE_TITLES = {
    "home", "about", "about us", "contact", "contact us", "login", "sign in",
    "sitemap", "read more", "learn more", "view all", "click here", "feedback",
    "rti", "alumni", "library", "hostel", "prospectus", "university website",
    "student portal", "recruitment portal", "e-samarth", "back", "next", "previous",
    "academics", "faculties & dept.", "facilities", "admissions", "examinations",
    "training & placement", "student corner", "accolades & accreditations",
}


def fetch_html(url: str) -> str:
    """Fetch a webpage, retrying without strict SSL if a university cert is misconfigured."""
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        return resp.text
    except requests.exceptions.SSLError:
        resp = requests.get(url, headers=HEADERS, timeout=30, verify=False)
        resp.raise_for_status()
        return resp.text


def clean_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    text = re.sub(r"^(?:new\s*)+", "", text, flags=re.IGNORECASE).strip(" -:*•")
    return text


def is_valid_notice(title: str, href: str) -> bool:
    if not title or len(title) < 12:
        return False
    if title.lower() in IGNORE_TITLES:
        return False
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
        return False
    return True


def parse_samarth_notices(url: str) -> list[dict]:
    """Parse table rows on dcrustmadm.samarth.edu.in/index.php/notifications/index."""
    soup = BeautifulSoup(fetch_html(url), "html.parser")
    items = []
    seen_ids = set()

    for row in soup.select("table tbody tr, table tr"):
        cols = row.find_all("td")
        if len(cols) < 2:
            continue
        date_text = clean_text(cols[0].get_text(" ", strip=True))
        link_tag = row.find("a", href=True)
        title = clean_text(cols[-1].get_text(" ", strip=True))
        href = link_tag["href"].strip() if link_tag else ""
        full_link = urljoin(url, href) if href else url

        if not title or len(title) < 5:
            continue
        item_id = f"{full_link}|{title}"
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)
        items.append({
            "id": item_id,
            "title": title,
            "date": date_text,
            "link": full_link,
        })

    return items


def parse_generic_notices(url: str, pdf_or_notice_only: bool = False) -> list[dict]:
    """Parse notice/document links from DCRUST main and EDP examination pages."""
    soup = BeautifulSoup(fetch_html(url), "html.parser")

    # Strip navigation and footer blocks so menu items aren't treated as notices
    for tag in soup.select("nav, footer"):
        tag.decompose()

    items = []
    seen_ids = set()

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        title = clean_text(a.get_text(" ", strip=True))
        if not is_valid_notice(title, href):
            continue

        full_link = urljoin(url, href)
        href_lower = full_link.lower()

        if pdf_or_notice_only:
            is_doc = any(
                ext in href_lower
                for ext in (".pdf", ".doc", ".docx", ".xls", ".xlsx", "notice", "notification", "circular", "upload", "pdf/")
            )
            in_notice_box = a.find_parent(["marquee", "table", "ul", "ol"]) is not None
            if not (is_doc or in_notice_box):
                continue

        item_id = full_link if any(ext in href_lower for ext in (".pdf", ".doc", ".docx")) else f"{full_link}|{title}"
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)
        items.append({
            "id": item_id,
            "title": title,
            "date": "",
            "link": full_link,
        })

    return items


SOURCES = [
    {
        "key": "dcrust_main",
        "label": "DCRUST Main Website",
        "url": "https://dcrustm.ac.in/",
        "parser": lambda u: parse_generic_notices(u, pdf_or_notice_only=False),
    },
    {
        "key": "dcrust_edp_home",
        "label": "DCRUST Exam Wing (EDP)",
        "url": "https://www.dcrustedp.in/",
        "parser": lambda u: parse_generic_notices(u, pdf_or_notice_only=True),
    },
    {
        "key": "dcrust_edp_datesheet",
        "label": "DCRUST Exam Datesheet",
        "url": "https://www.dcrustedp.in/datesheetNew.php",
        "parser": lambda u: parse_generic_notices(u, pdf_or_notice_only=False),
    },
    {
        "key": "dcrust_samarth",
        "label": "DCRUST Samarth Portal",
        "url": "https://dcrustmadm.samarth.edu.in/index.php/notifications/index",
        "parser": parse_samarth_notices,
    },
]


def send_telegram(text: str) -> None:
    api_url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    resp = requests.post(api_url, json=payload, timeout=20)
    resp.raise_for_status()


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def main() -> None:
    state = load_state()
    state_changed = False

    for src in SOURCES:
        key = src["key"]
        label = src["label"]
        url = src["url"]

        try:
            current_items = src["parser"](url)
        except Exception as exc:
            print(f"[ERROR] Failed to fetch {label} ({url}): {exc}")
            continue

        if not current_items:
            print(f"[WARN] No items parsed from {label} ({url}). Skipping.")
            continue

        # First successful fetch for this portal: save baseline without flooding Telegram
        if key not in state:
            state[key] = [item["id"] for item in current_items]
            state_changed = True
            print(f"[INIT] {label}: saved baseline of {len(current_items)} items.")
            continue

        seen = set(state[key])
        new_items = [item for item in current_items if item["id"] not in seen]

        if not new_items:
            print(f"[OK] {label}: no new updates ({len(current_items)} checked).")
            continue

        # Send oldest-first (cap at 15 per run to prevent accidental spam if a site redesigns)
        for item in reversed(new_items[:15]):
            safe_label = html.escape(label)
            safe_title = html.escape(item["title"])
            safe_link = html.escape(item["link"], quote=True)
            date_line = f"\n<i>{html.escape(item['date'])}</i>" if item["date"] else ""

            msg = (
                f"<b>[{safe_label}]</b>{date_line}\n"
                f"{safe_title}\n\n"
                f"<a href=\"{safe_link}\">Open Notice</a>"
            )
            send_telegram(msg)
            time.sleep(1)

        # Record all newly seen items so they won't repeat
        for item in new_items:
            seen.add(item["id"])
        state[key] = list(seen)
        state_changed = True
        print(f"[SENT] {label}: sent {min(len(new_items), 15)} new update(s).")

    if state_changed:
        save_state(state)


if __name__ == "__main__":
    main()
