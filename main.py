import asyncio
import json
import os
import re
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup, Tag
from dotenv import load_dotenv
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup


BASE_URL = 'https://www.asuit.tn.it'
SEARCH_PAGE_URL = f'{BASE_URL}/mmgpls'

# Load the comuni list with search_type=comune, because the page shows
# "No municipality data available" without it
COMUNE_LIST_URL = f'{SEARCH_PAGE_URL}?search_type=comune'

# Reinitialize state files with another version, so that a format change
# doesn't report every doctor as changed
STATE_VERSION = 2

# Retry failed requests 3 times (after 0s, 10s, 20s), because the ASUIT website
# sometimes stops responding for a few seconds
session = requests.Session()
session.mount('https://', HTTPAdapter(max_retries=Retry(
    total=3,
    backoff_factor=5,
    status_forcelist=[429, 500, 502, 503, 504],
)))


# Configuration Functions

def get_data_file_path() -> str:
    """Get path to doctor_state.json file."""
    data_dir = os.getenv('DATA_DIR', '.')
    return os.path.join(data_dir, 'doctor_state.json')


def load_state() -> dict[str, Any] | None:
    """
    Load doctor state from JSON file.

    Returns:
        dict with keys 'version' and 'doctors'
        None if the file doesn't exist, can't be parsed or has another version
    """
    file_path = get_data_file_path()
    if not os.path.exists(file_path):
        return None

    try:
        with open(file_path, encoding='utf-8') as f:
            state = json.load(f)
    except json.JSONDecodeError as e:
        print(f"Warning: Failed to parse state file: {e}")
        return None

    if state.get('version') != STATE_VERSION:
        print(f"State file has version {state.get('version')}, expected {STATE_VERSION}")
        return None

    return state


def save_state(state: dict[str, Any]) -> None:
    """
    Save doctor state to JSON file.

    Args:
        state: dict with 'version' and 'doctors' keys
    """
    file_path = get_data_file_path()
    os.makedirs(os.path.dirname(file_path) or '.', exist_ok=True)
    with open(file_path, 'w', encoding='utf-8') as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def get_comune_search_url(comune_code: str) -> str:
    """
    Build the URL that lists the MMG of a comune.

    Args:
        comune_code: ISTAT code of the comune (e.g., 022006)
    """
    return f"{SEARCH_PAGE_URL}?search_type=comune&codice_comune={comune_code}&cerca_mmg=1"


def get_button_url() -> str:
    """
    Build the URL for the Telegram message button.

    Returns:
        The results page in comune mode, the comune search page in ambito mode
    """
    if os.getenv('SEARCH_MODE', '').lower() == 'comune':
        return get_comune_search_url(os.getenv('COMUNE_CODE', ''))
    return COMUNE_LIST_URL


def validate_search_config() -> None:
    """
    Check that SEARCH_MODE and the matching variable are set.

    Raises:
        ValueError: if SEARCH_MODE is invalid or required params missing
    """
    search_mode = os.getenv('SEARCH_MODE', '').lower()

    if search_mode == 'ambito':
        if not os.getenv('AMBITO_NAME'):
            raise ValueError("AMBITO_NAME required when SEARCH_MODE=ambito")
    elif search_mode == 'comune':
        if not os.getenv('COMUNE_CODE'):
            raise ValueError("COMUNE_CODE required when SEARCH_MODE=comune")
    else:
        raise ValueError(f"Invalid SEARCH_MODE: {search_mode}. Must be 'ambito' or 'comune'")


# Scraping Functions

def fetch_page(url: str) -> BeautifulSoup:
    """
    Fetch and parse a page.

    Raises:
        requests.RequestException: on HTTP errors
    """
    response = session.get(url, timeout=20)
    response.raise_for_status()
    return BeautifulSoup(response.text, 'html.parser')


def parse_comuni(soup: BeautifulSoup) -> list[dict[str, str]]:
    """
    Parse the comuni from the MMG comune dropdown.

    Returns:
        List of dicts with keys:
        - code: ISTAT code (e.g., 022006)
        - name: comune name (e.g., ARCO)
        - ambito: group of comuni (e.g., TN - SANITARIO CENTRO SUD 2)

    Raises:
        ValueError: if the dropdown is missing or empty
    """
    options = soup.select('#comune_mmg_dropdown .medico-dropdown-option')
    if not options:
        raise ValueError("Comune dropdown not found or empty")

    comuni = []
    for option in options:
        name = option.find('strong')
        ambito = option.find('small')
        comuni.append({
            'code': option.get('data-value', ''),
            'name': name.get_text(strip=True) if name else '',
            'ambito': ambito.get_text(strip=True) if ambito else '',
        })
    return comuni


def parse_doctor_ids(soup: BeautifulSoup) -> dict[str, str]:
    """
    Map each doctor page path to the doctor code, using the MMG name dropdown.

    Returns:
        dict like {'/mmgpls/andreasi-giacomo': '15837'}

    Raises:
        ValueError: if the dropdown is missing or empty
    """
    options = soup.select('#mmg_dropdown .medico-dropdown-option')
    if not options:
        raise ValueError("MMG name dropdown not found or empty")

    return {
        option['data-detail-url']: option['data-value']
        for option in options
        if option.get('data-detail-url') and option.get('data-value')
    }


def parse_comune_results(soup: BeautifulSoup) -> list[dict[str, str]]:
    """
    Parse the MMG results of a comune search.

    Returns:
        List of dicts with keys 'path', 'name' and 'availability'

    Raises:
        ValueError: if the page structure doesn't match the expected format
    """
    # Read the results from the MMG card, because the PLS card has its own.
    # Find the card by its header, because some comune pages omit the comune dropdown.
    mmg_header = soup.select_one('.mmg-header')
    mmg_card = mmg_header.find_parent(class_='card') if mmg_header else None
    results = mmg_card.select_one('.search-results-comune') if isinstance(mmg_card, Tag) else None
    if results is None:
        raise ValueError("MMG results container not found in page")

    doctors = []
    for row in results.select('tr.medico-row'):
        match = re.search(r"window\.location='([^']+)'", row.get('onclick', ''))
        if not match:
            raise ValueError(f"No detail link found in row: {row.get_text(' ', strip=True)}")

        name = row.find('strong')
        badge = row.select_one('.disp-badge')
        if not name or not badge or not badge.get('title'):
            raise ValueError(f"Unexpected row format: {row.get_text(' ', strip=True)}")

        doctors.append({
            'path': match.group(1),
            'name': name.get_text(strip=True),
            'availability': badge['title'],
        })

    return doctors


def select_comuni(comuni: list[dict[str, str]]) -> list[dict[str, str]]:
    """
    Pick the comuni to search, based on SEARCH_MODE.

    Raises:
        ValueError: if AMBITO_NAME or COMUNE_CODE match no comune
    """
    if os.getenv('SEARCH_MODE', '').lower() == 'ambito':
        ambito_name = os.getenv('AMBITO_NAME', '').strip()
        selected = [c for c in comuni if c['ambito'].lower() == ambito_name.lower()]
        if not selected:
            ambiti = sorted({c['ambito'] for c in comuni})
            raise ValueError(f"No comuni found for AMBITO_NAME={ambito_name!r}. Available: {', '.join(ambiti)}")
        return selected

    comune_code = os.getenv('COMUNE_CODE', '').strip()
    selected = [c for c in comuni if c['code'] == comune_code]
    if not selected:
        raise ValueError(f"No comune found for COMUNE_CODE={comune_code!r}")
    return selected


def scrape_doctor_list() -> list[dict[str, Any]]:
    """
    Scrape the MMG of the configured comuni from the ASUIT website.

    Returns:
        List of doctor dicts with keys:
        - id: doctor code (or the page path if the code is missing)
        - name: last name and first name, as shown on the website
        - availability: availability label (e.g., Disponibile, Limitata)
        - locations: names of the searched comuni where the doctor works

    Raises:
        requests.RequestException: on HTTP errors
        ValueError: if the page structure doesn't match the expected format
    """
    print(f"Fetching comuni list: {COMUNE_LIST_URL}")
    soup = fetch_page(COMUNE_LIST_URL)
    all_comuni = parse_comuni(soup)
    doctor_ids = parse_doctor_ids(soup)
    print(f"Found {len(all_comuni)} comuni and {len(doctor_ids)} doctor codes")

    comuni = select_comuni(all_comuni)
    print(f"Searching {len(comuni)} comuni: {', '.join(c['name'] for c in comuni)}")

    doctors: dict[str, dict[str, Any]] = {}
    for index, comune in enumerate(comuni, start=1):
        # Rate limiting
        time.sleep(1)

        url = get_comune_search_url(comune['code'])
        print(f"[{index}/{len(comuni)}] {comune['name']} ({comune['code']}): {url}")
        rows = parse_comune_results(fetch_page(url))
        print(f"[{index}/{len(comuni)}] {comune['name']}: {len(rows)} doctors")

        for row in rows:
            doctor_id = doctor_ids.get(row['path'])
            if not doctor_id:
                print(f"Warning: No doctor code found for {row['path']}, using the path as ID")
                doctor_id = row['path']

            doctor = doctors.setdefault(doctor_id, {
                'id': doctor_id,
                'name': row['name'],
                'availability': row['availability'],
                'locations': [],
            })
            if comune['name'] not in doctor['locations']:
                doctor['locations'].append(comune['name'])

    return list(doctors.values())


def detect_changes(
        current_doctors: list[dict[str, Any]],
        previous_state: dict[str, Any],
) -> dict[str, Any]:
    """
    Detect changes between current scrape and previous state.

    Args:
        current_doctors: List of doctor dicts from scrape_doctor_list()
        previous_state: Previous state dict with 'doctors' key

    Returns:
        dict with keys:
        - added: list of doctor dicts (new doctors)
        - removed: list of doctor dicts (removed doctors)
        - changed: list of tuples (doctor_dict, old_availability, new_availability)
    """
    current_ids = {d['id']: d for d in current_doctors}
    previous_ids = previous_state.get('doctors', {})

    changes: dict[str, Any] = {
        'added': [d for doc_id, d in current_ids.items() if doc_id not in previous_ids],
        'removed': [d for doc_id, d in previous_ids.items() if doc_id not in current_ids],
        'changed': [],
    }

    for doc_id, current_doctor in current_ids.items():
        previous_doctor = previous_ids.get(doc_id)
        if previous_doctor and current_doctor['availability'] != previous_doctor['availability']:
            changes['changed'].append((
                current_doctor,
                previous_doctor['availability'],
                current_doctor['availability']
            ))

    return changes


# Telegram Functions

def escape_markdown(text: str) -> str:
    """Escape special characters for Telegram MarkdownV2."""
    special_chars = ['_', '*', '[', ']', '(', ')', '~', '`', '>', '#', '+', '-', '=', '|', '{', '}', '.', '!']
    for char in special_chars:
        text = text.replace(char, f'\\{char}')
    return text


def format_doctor(doctor: dict[str, Any]) -> str:
    """Format single doctor entry."""
    locations = ', '.join(doctor.get('locations', [])) or 'N/A'
    return f"  • *{escape_markdown(doctor['name'])}* \\({escape_markdown(locations)}\\)"


def format_telegram_message(changes: dict[str, Any]) -> str:
    """
    Format changes into a Telegram message with MarkdownV2.

    Args:
        changes: dict from detect_changes()

    Returns:
        Formatted message string with proper escaping
    """
    message_parts = []

    # Header
    message_parts.append("🏥 *Aggiornamento medici di medicina generale*")

    # Added doctors
    if changes['added']:
        message_parts.append(f"➕ *Medici aggiunti* \\({len(changes['added'])}\\):")

        # Group added doctors by availability
        availability_groups: dict[str, list] = {}
        for doctor in changes['added']:
            availability_groups.setdefault(doctor['availability'], []).append(doctor)

        for avail_status, doctors in availability_groups.items():
            message_parts.append(f"\n_{escape_markdown(avail_status)}_:")
            for doctor in doctors:
                message_parts.append(format_doctor(doctor))

    # Removed doctors
    if changes['removed']:
        message_parts.append(f"\n➖ *Medici rimossi* \\({len(changes['removed'])}\\):")
        for doctor in changes['removed']:
            message_parts.append(format_doctor(doctor))

    # Changed availability
    if changes['changed']:
        message_parts.append(f"\n🔄 *Cambio disponibilità* \\({len(changes['changed'])}\\):")
        for doctor, old_avail, new_avail in changes['changed']:
            message_parts.append(
                f"{format_doctor(doctor)}\n"
                f"    {escape_markdown(old_avail)} → {escape_markdown(new_avail)}"
            )

    return '\n'.join(message_parts)


async def post_to_telegram(changes: dict[str, Any]) -> None:
    """
    Post changes to Telegram channel.

    Args:
        changes: dict from detect_changes()

    Raises:
        telegram.error.TelegramError: on posting failures
    """
    bot = Bot(token=os.getenv('BOT_TOKEN'))
    channel_id = os.getenv('CHANNEL_ID')

    message = format_telegram_message(changes)

    # Check message length (Telegram limit is 4096 characters)
    if len(message) > 4000:
        print("Warning: Message exceeds 4000 characters, might be truncated")

    # Create inline keyboard with link to search page
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 Cerca medico", url=get_button_url())]
    ])

    await bot.send_message(
        chat_id=channel_id,
        text=message,
        parse_mode='MarkdownV2',
        reply_markup=keyboard,
        disable_web_page_preview=True
    )


def main() -> int:
    # Load environment variables
    load_dotenv()

    # Validate required env vars
    required_vars = ['BOT_TOKEN', 'CHANNEL_ID', 'SEARCH_MODE']
    missing_vars = [var for var in required_vars if not os.getenv(var)]
    if missing_vars:
        print(f"Error: Missing required env vars: {', '.join(missing_vars)}")
        return 1

    validate_search_config()

    # Load previous state
    state = load_state()
    if state is not None:
        print(f"Loaded state with {len(state['doctors'])} doctors")

    # Scrape current doctor list
    current_doctors = scrape_doctor_list()
    print(f"Scraped {len(current_doctors)} doctors")

    if not current_doctors:
        print("Error: No doctors found in scrape")
        return 1

    new_state = {
        'version': STATE_VERSION,
        'doctors': {d['id']: d for d in current_doctors},
    }

    # First run: initialize state without posting
    if state is None:
        print("First run: initializing state")
        save_state(new_state)
        print(f"✓ Initialized state with {len(current_doctors)} doctors")
        print("Future runs will detect and post changes")
        return 0

    # Detect changes
    changes = detect_changes(current_doctors, state)

    total_changes = len(changes['added']) + len(changes['removed']) + len(changes['changed'])
    print(f"Detected {total_changes} changes:")
    print(f"  Added: {len(changes['added'])}")
    print(f"  Removed: {len(changes['removed'])}")
    print(f"  Changed: {len(changes['changed'])}")

    # Post to Telegram if there are changes
    if total_changes > 0:
        asyncio.run(post_to_telegram(changes))
        print("✓ Posted changes to Telegram")
    else:
        print("No changes to post")

    # Save updated state
    save_state(new_state)
    print("✓ State saved")

    return 0


if __name__ == '__main__':
    exit(main())
