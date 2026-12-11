# Overwatch stat tracker

Saves Overwatch 2 players' ranks and hero stats over time, so you can see how they change. Blizzard's career page only
shows where you are now, so this takes snapshots of it and keeps them in a SQLite database.

It can also log the map and result of each game by reading the screen with OCR.

## Setup

You need Python 3.11 or newer.

```
pip install -r requirements.txt
python app.py search YourName          # find your player ID
python app.py add YourName-1234
python app.py track                    # save a snapshot of everyone you've added
```

The player's career profile has to be public.

## Commands

| Command | What it does |
|---|---|
| `track [player]` | Save a snapshot now |
| `autotrack -i 30` | Save a snapshot of everyone every 30 minutes |
| `watch [player]` | Check for new matches and log wins and losses. Blizzard's stats can lag 5 to 15 minutes, and the map is logged as "unknown". |
| `overview <player>` | Current ranks |
| `heroes <player>` | Top heroes |
| `ranks <player>` | Rank history |
| `ranktrend <player> <role>` | Rank over time for tank, damage or support |
| `herotrend <player> <hero>` | One hero's stats over time |
| `log-game <player> <map> <result>` | Log a game by hand |
| `map-stats <player>` | Wins and losses by map |
| `games <player>` | Recent logged games |

Run them with `python app.py`, and add `--help` to any of them for its options.

## Screen reader and GUI (Windows)

```
pip install mss Pillow pytesseract
winget install UB-Mannheim.TesseractOCR
```

`python app.py read-screen YourName-1234` watches the game and logs the map and result of each match. `gui.pyw` does
the same from a window, and can also scan the in-game history screen, take snapshots, edit logged games and show stats.

## Docker

```
docker build -t ow-tracker .
docker run --rm -v "$(pwd)/data:/app/data" ow-tracker track
```

Docker can't see your screen, so the screen reader has to run directly on the gaming PC.

## Code

| File | What it does |
|---|---|
| `app.py` | The commands |
| `scraper.py` | Reads Blizzard's career page |
| `api.py` | Player search, through the OverFast API, and pulling ranks and hero stats out of the data |
| `tracker.py`, `watcher.py` | Snapshots, and working out match results by comparing them |
| `screen_reader.py`, `gui.pyw` | OCR and the window |
| `database.py`, `display.py` | SQLite storage and the tables that get printed |
