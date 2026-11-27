# Nexus

A modular, multi-language Discord bot with a generous free tier – leveling, tickets, stream alerts, moderation, AutoMod & anti-nuke, giveaways, reaction roles and more.

👉 [Add Nexus to Discord](https://discord.com/oauth2/authorize?client_id=1510643364104765460) · [Website](https://trynexus.de) · [Dashboard](https://dashboard.trynexus.de) · [Wiki](https://trynexus.de/en/wiki/) · [Support server](https://discord.gg/YFCrvBb6t3)

## About this repository

This is the source code of the official Nexus bot, published for transparency and community contributions. It is licensed under the **AGPL-3.0**.

- The hosted bot at trynexus.de is the recommended way to use Nexus.
- Self-hosting is possible but **not officially supported**: you need your own Discord application, a MariaDB database and a configuration based on `config.example.py`. No secrets or production data are part of this repository.
- The web dashboard and the website live in separate projects.

## Features

- **Moderation:** warnings, timeouts, kicks and bans with a traceable log
- **AutoMod:** word lists and presets, name and link filters, honeypot channels and automatic escalation – built on Discord's native AutoMod
- **Anti-nuke Shield:** detects attacks and restores deleted channels, roles and bans
- **Leveling:** XP for chat and voice, level roles, MEE6 import
- **Stream alerts:** Twitch, YouTube and Kick, plus your Twitch stream schedule as Discord events
- **Community:** tickets, giveaways, reaction roles, welcome, goodbye and boost messages, saved and scheduled embeds
- **Languages:** German, English, Spanish and Portuguese

Every module can be turned on or off per server.

## Tech stack

Python 3.14 · discord.py · MariaDB (aiomysql) · Pillow · Docker

## Project structure

| Folder | Content |
|---|---|
| `cogs/` | Slash commands and event listeners per module |
| `systems/` | Shared logic (UI base classes, premium, permissions, …) |
| `database/` | Database access layer |
| `dashboard/` | Internal API used by the web dashboard |
| `integrations/` | Twitch, YouTube and Kick webhooks |
| `lists/` | Server count updates for bot lists (top.gg, discordbotlist.com, BotBoard) |
| `translations/` | German, English, Spanish and Portuguese |
| `tools/` | Checks for translations, imports and interaction handling |
| `tests/` | Automated tests (pytest) |

## Configuration

Copy `config.example.py` to `config.py` and fill in your IDs and database settings. Secrets are never stored in the code: each one is read from a file (Docker secrets under `/run/secrets/` by default). To use another path, set the matching `*_FILE` environment variable, e.g. `DISCORD_TOKEN_FILE`.

## Checks

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check .
python tools/check.py               # translations, emojis, forbidden patterns
python tools/check_interactions.py  # interaction handling
```

## Contributing

Small fixes and translations are welcome – see [Contributing.md](Contributing.md).

## Security

Please **do not** report security issues publicly. Contact us privately via the [support server](https://discord.gg/YFCrvBb6t3) instead.

## License

[AGPL-3.0](LICENSE) – if you run a modified version as a service, you must make your source code available under the same license.
