# TG-dlp

A tool for downloading videos and images from various online platforms and sharing them directly in chats.

## Features

- Download videos and images from supported online platforms.
- Send downloaded media directly to Telegram chats.
- Select video quality and codec where supported.
- Download audio separately.
- Manage browser cookies through the host configuration.

## Requirements

- Python 3
- pip
- A Telegram Bot Token
- sqlite3 (once the sqlite migration is included)

## Installation

Clone the repository:

```bash
git clone https://github.com/HotcatDev/tg-dlp.git
cd REPOSITORY
```

### Windows

Create a virtual environment:

```powershell
py -m venv .venv
```

Activate it:

```powershell
.venv\Scripts\Activate.ps1
```

Install dependencies:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Start the bot:

```bash
python main.py
```

### Linux

Create a virtual environment:

```bash
python3 -m venv .venv
```

Activate it:

**Bash / Zsh:**

```bash
source .venv/bin/activate
```

**Fish:**

```fish
source .venv/bin/activate.fish
```

**C shell:**

```csh
source .venv/bin/activate.csh
```

**Nushell:**

```nu
overlay use .venv/bin/activate.nu
```

Install dependencies:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Start the bot:

```bash
python main.py
```

## Configuration

Create a `token.env` file in the project root and fill in the required configuration values.

**Never publish `token.env` or share your bot token, passwords, cookies, or other private credentials.**

## License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.
