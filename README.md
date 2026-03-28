# MBTA Timer

A personal commute countdown app for the MBTA Red Line. Shows a live timer for when you need to leave home to catch a train, with a live map of train positions.

## Features

- **To Work** tab: counts down until you must leave for Alewife
- **To Home** tab: counts down until you must leave Kendall/MIT
- Live train position map on both tabs
- Adjustable walk times via in-app settings
- PWA-ready (installable on iPhone home screen)

## Requirements

- Python 3.10+
- An [MBTA API key](https://api-v3.mbta.com/) (free)

## Setup

```bash
# 1. Clone the repo
git clone https://github.com/YOUR_USERNAME/mbta-timer.git
cd mbta-timer

# 2. Create a virtual environment and install dependencies
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# 3. Configure your credentials
cp .env.example .env
# Edit .env and set your MBTA_API_KEY

# 4. Run the server
python server.py
```

Then open `http://localhost:8000` in your browser.

## Systemd service (Linux, to run on boot)

Edit `mbta-timer.service` to match your username and paths, then:

```bash
sudo cp mbta-timer.service /etc/systemd/system/
sudo systemctl enable --now mbta-timer
```

## Customization

Walk times and other settings can be adjusted in the app's settings panel (gear icon), or by editing `.env` directly.
