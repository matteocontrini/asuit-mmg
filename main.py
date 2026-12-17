import json
import logging
import os
import re
import time
from typing import Any
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup, Tag
from dotenv import load_dotenv


BASE_URL = 'https://www.asuit.tn.it'
SEARCH_PAGE_URL = f'{BASE_URL}/mmgpls'

# Load the comuni list with search_type=comune, because the page shows
# "No municipality data available" without it
COMUNE_LIST_URL = f'{SEARCH_PAGE_URL}?search_type=comune'

# Reinitialize state files with another version, so that a format change
# doesn't report every doctor as changed
STATE_VERSION = 2


class IncompleteDataError(Exception):
    """The website responded, but some comuni or doctors are temporarily missing."""


class LoggingRetry(Retry):
    """Retry that prints each retry to stdout."""

    def increment(self, method=None, url=None, response=None, error=None, *args, **kwargs):
        # Call the parent first, so that nothing is printed when it raises
        # because no retries are left
        new_retry = super().increment(method, url, response, error, *args, **kwargs)
        reason = error if error else f'HTTP {response.status}'
        print(f"Retrying {method} {url} after {reason} ({new_retry.total} retries left)")
        return new_retry


# Hide urllib3 retry warnings on stderr, because LoggingRetry prints them to stdout
logging.getLogger('urllib3.connectionpool').setLevel(logging.ERROR)

# Retry failed requests 3 times (after 0s, 10s, 20s), because the ASUIT website
# sometimes stops responding for a few seconds
session = requests.Session()
session.mount('https://', HTTPAdapter(max_retries=LoggingRetry(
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


def get_doctor_url(path: str) -> str:
    """
    Build the URL of a doctor page.

    Args:
        path: page path from the search results (e.g., /mmgpls/andreasi-giacomo)
    """
    return BASE_URL + quote(path, safe='/')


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
    # Add a unique parameter to skip the website cache. The website sometimes
    # caches pages without the comuni or the doctors for hours.
    response = session.get(url, params={'_': time.time_ns()}, timeout=20)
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
        IncompleteDataError: if the website says that the comuni are unavailable
        ValueError: if the dropdown is missing or empty for another reason
    """
    options = soup.select('#comune_mmg_dropdown .medico-dropdown-option')
    if not options:
        if soup.find(string=re.compile('No municipality data available')):
            raise IncompleteDataError("The website returned no comuni data")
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


def get_known_comuni(state: dict[str, Any] | None) -> set[str]:
    """Get the names of the comuni that have at least one doctor in the state."""
    if state is None:
        return set()
    return {name for doctor in state['doctors'].values() for name in doctor['locations']}


def scrape_doctor_list(known_comuni: set[str]) -> list[dict[str, Any]]:
    """
    Scrape the MMG of the configured comuni from the ASUIT website.

    Args:
        known_comuni: names of the comuni that had doctors in the previous run

    Returns:
        List of doctor dicts with keys:
        - id: doctor code (or the page path if the code is missing)
        - name: last name and first name, as shown on the website
        - availability: availability label (e.g., Disponibile, Limitata)
        - path: page path of the doctor (e.g., /mmgpls/andreasi-giacomo)
        - locations: names of the searched comuni where the doctor works

    Raises:
        requests.RequestException: on HTTP errors
        IncompleteDataError: if the comuni data is unavailable, or if a comune
            in known_comuni has no doctors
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

        # Reject an empty result only for comuni that had doctors, because the
        # website sometimes omits them, but some small comuni never have any
        if not rows and comune['name'] in known_comuni:
            raise IncompleteDataError(f"{comune['name']} has no doctors, but it had some in the previous run")

        for row in rows:
            doctor_id = doctor_ids.get(row['path'])
            if not doctor_id:
                print(f"Warning: No doctor code found for {row['path']}, using the path as ID")
                doctor_id = row['path']

            doctor = doctors.setdefault(doctor_id, {
                'id': doctor_id,
                'name': row['name'],
                'availability': row['availability'],
                'path': row['path'],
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
    """Escape the characters that Markdown and table cells treat as syntax."""
    return re.sub(r'([\\`*_\[\]<>|~#!])', r'\\\1', text)


def format_doctor_row(doctor: dict[str, Any], availability: str, link: bool = True) -> str:
    """
    Format a doctor as a table row with name, comuni and availability.

    Args:
        doctor: doctor dict from scrape_doctor_list() or from the state
        availability: text for the availability cell
        link: link the name to the doctor page
    """
    name = escape_markdown(doctor['name'])
    if link and doctor.get('path'):
        name = f"[{name}]({get_doctor_url(doctor['path'])})"
    locations = ', '.join(doctor.get('locations', [])) or 'N/A'
    return f"| **{name}** | {escape_markdown(locations)} | {escape_markdown(availability)} |"


def format_table(title: str, rows: list[str]) -> str:
    """Format a message section with a heading and a table of doctors."""
    return '\n'.join([
        f"### {title} ({len(rows)})",
        "",
        "| Medico | Comune | Disponibilità |",
        "|---|---|---|",
        *rows,
    ])


def format_telegram_message(changes: dict[str, Any]) -> str:
    """
    Format changes into a Telegram rich message in Markdown.

    Args:
        changes: dict from detect_changes()
    """
    sections = ["## 🏥 Aggiornamento medici di medicina generale"]

    if changes['added']:
        sections.append(format_table("➕ Medici aggiunti", [
            format_doctor_row(doctor, doctor['availability'])
            for doctor in changes['added']
        ]))

    # Leave removed doctors without a link, because their page may no longer exist
    if changes['removed']:
        sections.append(format_table("➖ Medici rimossi", [
            format_doctor_row(doctor, doctor['availability'], link=False)
            for doctor in changes['removed']
        ]))

    if changes['changed']:
        sections.append(format_table("🔄 Cambio disponibilità", [
            format_doctor_row(doctor, f"{old_avail} → {new_avail}")
            for doctor, old_avail, new_avail in changes['changed']
        ]))

    return '\n\n'.join(sections)


def post_to_telegram(changes: dict[str, Any]) -> None:
    """
    Post changes to Telegram channel.

    Args:
        changes: dict from detect_changes()

    Raises:
        requests.RequestException: on network errors
        RuntimeError: if Telegram rejects the message or the response isn't JSON
    """
    message = format_telegram_message(changes)

    # Check the rich message limits: 32768 characters and 500 blocks, where each table row is a block
    total_changes = len(changes['added']) + len(changes['removed']) + len(changes['changed'])
    if len(message) > 32768 or total_changes > 450:
        print("Warning: Message might exceed the Telegram rich message limits")

    # Retry up to 3 times when the connection fails. Don't retry read timeouts,
    # because Telegram might have already posted the message
    retries_left = 3
    while True:
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{os.getenv('BOT_TOKEN')}/sendRichMessage",
                json={
                    'chat_id': os.getenv('CHANNEL_ID'),
                    'rich_message': {'markdown': message},
                },
                timeout=20,
            )
            break
        except requests.ConnectionError as e:
            if retries_left == 0:
                raise
            retries_left -= 1
            # Print only the error type, because the error message can contain the bot token
            print(f"Retrying Telegram post after {type(e).__name__} ({retries_left} retries left)")
            time.sleep(5)

    try:
        body = response.json()
    except requests.JSONDecodeError:
        raise RuntimeError(f"Telegram error {response.status_code}: {response.text[:200]}")
    if not body.get('ok'):
        raise RuntimeError(f"Telegram error {body.get('error_code')}: {body.get('description')}")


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
    try:
        current_doctors = scrape_doctor_list(get_known_comuni(state))
    except IncompleteDataError as e:
        # Keep the previous state, so that the next run compares with complete data
        print(f"Skipping this run: {e}")
        return 0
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
        post_to_telegram(changes)
        print("✓ Posted changes to Telegram")
    else:
        print("No changes to post")

    # Save updated state
    save_state(new_state)
    print("✓ State saved")

    return 0


if __name__ == '__main__':
    exit(main())
