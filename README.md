# Source Ledger (Deadlock)

A small local app that shows where each hero's damage, healing and damage negation
come from: items, kit abilities & passives, or weapon & melee.

## Run it

1. `python -m pip install boon-deadlock polars` (once)
2. Put your `.dem` replays in the `replays` folder.
3. Double-click `start.bat` (or run `python app.py`). Your browser opens the app.

Pick a replay on the left, then a hero. "All heroes" compares everyone at once.
Results are cached in `.cache`, so reopening a replay is instant. Everything stays
on your machine. Close the black window to stop the app.

## Icons and fonts

- Icons: on first launch the app tries to download hero and item icons from the community
  Deadlock Assets API into an `icons` folder (needs internet once). If it fails, the sidebar
  shows the exact error and a "Try again" button. The app works fine without icons.
  You can also add your own: `icons/heroes/<hero id>.png` and `icons/items/<internal name>.png`.
- Fonts: put `ValveOccult-SemiBold.ttf` (titles) and `ValvePulp-Bold.ttf` (everything else) in the
  `fonts` folder, then restart. If they're missing, the sidebar says so and the black window
  prints where they should go.

## If an item or ability lands in the wrong category

Categories are guessed from internal names (`upgrade_*` = item, `ability_*` = kit).
To see what a replay contains:

    python deadlock_breakdown.py replays\yourfile.dem --list-sources

To fix one, create `overrides.json` next to `app.py`:

    {"some_internal_name": "Items"}

Valid categories: Items, Kit abilities & passives, Weapon & melee, Other.

## Limits

- Damage is exact per hit. Healing comes from interval data in the post-match summary.
- Negation shows what resists and barriers really stopped. The replay doesn't say which
  item gave which resist, so resist bonuses are listed separately.
- Replays from before Sept 29, 2026 need boon-deadlock 0.10.0 or earlier.

The old single-file report still works: `python deadlock_breakdown.py file.dem -o report.html`.
