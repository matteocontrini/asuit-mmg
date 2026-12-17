# Medici di medicina generale ASUIT

Scrapes ASUIT medical doctors (medici di medicina generale) and posts changes to Telegram.

> [!CAUTION]
> This project was vibe-coded with Claude Code, read and use at your own risk and don't judge :)

## Features

- Tracks doctor availability changes
- Supports ambito or comune search modes
- Groups notifications by availability status
- First-run initialization (no spam on initial setup)
- Detects both list changes (doctors added/removed) and availability status changes

## Setup

### Prerequisites

- Python 3.11 or higher
- uv package manager ([installation instructions](https://github.com/astral-sh/uv))

### Installation

1. Clone or download this repository
2. Install dependencies:

```bash
cd asuit-mmg
uv sync
```

3. Create `.env` file from template:

```bash
cp .env.example .env
```

4. Edit `.env` with your credentials and configuration

## Configuration

Edit the `.env` file with the following variables:

### Required variables

- `BOT_TOKEN`: Your Telegram bot token (get from [@BotFather](https://t.me/botfather))
- `CHANNEL_ID`: Telegram channel ID (e.g., `-1001234567890`) or username (e.g., `@your_channel`)
- `SEARCH_MODE`: Either `ambito` or `comune`

### Search mode configuration

Find the values in the comune dropdown of the [search page](https://www.asuit.tn.it/mmgpls?search_type=comune). Each comune shows its ambito below the name.

**For ambito mode:**
- `AMBITO_NAME`: The ambito, as shown in the comune dropdown. The script searches every comune of the ambito.

Example (Alto Garda e Ledro):
```bash
SEARCH_MODE=ambito
AMBITO_NAME=TN - SANITARIO CENTRO SUD 2
```

**For comune mode:**
- `COMUNE_CODE`: The ISTAT code of the comune (e.g., `022006` for Arco)

Example:
```bash
SEARCH_MODE=comune
COMUNE_CODE=022006
```

### Optional variables

- `DATA_DIR`: Directory where `doctor_state.json` will be stored (default: current directory)

## Usage

Run the scraper manually:

```bash
uv run python main.py
```

### First run

On the first run, or when the state file has an older format, the script will:
1. Scrape the current list of doctors
2. Save the state to `doctor_state.json`
3. Exit without posting to Telegram

This prevents spamming your channel with all existing doctors.

### Subsequent runs

On subsequent runs, the script will:
1. Scrape the current list of doctors
2. Compare with previous state
3. Detect changes (added doctors, removed doctors, availability changes)
4. Post changes to Telegram (if any)
5. Update the state file

### Incomplete data

The ASUIT website is bugged and sometimes returns pages with no data. For this reason, the script skips the run, without posting or updating the state, when:

- The website reports that the comuni data isn't available.
- A comune has no doctors, but it had at least one in the state file.

This will be removed once ASUIT fixes the website.

## Automation

The script runs once and exits, so schedule it with cron or a similar tool. Keep `DATA_DIR` on persistent storage: without the state file, the next run only initializes it again.

### Railway

[`.railway/railway.py`](.railway/railway.py) defines the Railway project with [Infrastructure as Code](https://docs.railway.com/infrastructure-as-code). It creates:

- A `scraper` service that deploys the `main` branch and runs every hour (UTC)
- A volume mounted at `/data`, where the service stores `doctor_state.json`

To create or update the project:

1. Install the [Railway CLI](https://docs.railway.com/cli) and log in with `railway login`.
2. Link the directory to a Railway project with `railway link`, or create a new project with `railway init`.
3. Preview the changes with `uv run railway config plan`. `uv run` lets the CLI import `railway_sdk` from the project's virtual environment.
4. Apply them with `uv run railway config apply`.
5. Set `BOT_TOKEN` and `CHANNEL_ID` on the service in the Railway dashboard. The configuration ignores these variables, so that they stay out of the repository.

To change the search, edit `SEARCH_MODE` and `AMBITO_NAME` (or `COMUNE_CODE`) in `.railway/railway.py` and apply again.

## How it works

The script reads the [ASUIT doctor search](https://www.asuit.tn.it/mmgpls?search_type=comune):

1. It loads the list of comuni and picks the ones to search: every comune of `AMBITO_NAME`, or only `COMUNE_CODE`.
2. It searches each comune and reads the name and availability of each doctor. A doctor who works in more than one comune appears in each search, so the script collects all their comuni.
3. It identifies each doctor by their numeric code, taken from the search-by-name dropdown.
4. It compares the doctors with `doctor_state.json` and finds the doctors added, the doctors removed and the changes in availability.
5. If there are changes, it posts one Telegram [rich message](https://core.telegram.org/bots/api#rich-messages), with a table for each kind of change. Each name links to the doctor page, except for removed doctors.
6. It saves the current doctors to `doctor_state.json`.

## Telegram message example

```markdown
## 🏥 Aggiornamento medici di medicina generale

### ➕ Medici aggiunti (2)

| Medico | Comune | Disponibilità |
|---|---|---|
| **[ROSSI MARIO](https://www.asuit.tn.it/mmgpls/rossi-mario)** | ARCO, RIVA DEL GARDA | Disponibile |
| **[BIANCHI LAURA](https://www.asuit.tn.it/mmgpls/bianchi-laura)** | LEDRO | Limitata |

### ➖ Medici rimossi (1)

| Medico | Comune | Disponibilità |
|---|---|---|
| **VERDI GIOVANNI** | DRO | Disponibile |

### 🔄 Cambio disponibilità (1)

| Medico | Comune | Disponibilità |
|---|---|---|
| **[NERI PAOLO](https://www.asuit.tn.it/mmgpls/neri-paolo)** | ARCO | Non disponibile → Disponibile |
```
