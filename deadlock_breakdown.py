#!/usr/bin/env python3
"""
Deadlock replay breakdown
=========================
Reads a Deadlock .dem replay with Boon and writes one self-contained HTML report
showing, per hero, where damage, healing and damage negation come from
(weapon / kit abilities & passives / items), over match time.

    pip install boon-deadlock polars
    python deadlock_breakdown.py match.dem -o report.html

What is exact and what is approximate
-------------------------------------
Damage    Exact per event: every hit carries an ability_id, which is resolved to a
          name and classified as weapon, kit or item (see classify()).
Healing   Taken from the post-match summary tables, which record healing by
          source in intervals (not per heal). Needs the replay to contain them.
Negation  Realised mitigation = pre_damage - damage on every hit the hero took,
          plus barrier absorption. The replay does not say which item produced
          which resist, so resist *bonuses* are shown as a separate timeline
          from Boon's stat_modifier_events (permanent stat gains).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import polars as pl

BUCKET_SECONDS = 30
CATEGORIES = ("Items", "Kit abilities & passives", "Weapon & melee", "Other")


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #
def classify(ability_id: int, name: str | None, overrides: dict[str, str]) -> str:
    """Bucket a damage/heal source. Heuristic on Deadlock internal names.

    Items use the `upgrade_` prefix, hero abilities use `ability_`, and weapon or
    melee sources contain 'weapon' / 'melee'. Anything else is 'Other'. Run with
    --list-sources to see the raw names in a replay and fix any wrong bucket via
    --overrides overrides.json  ({"internal_name": "Items", ...}).
    """
    if not ability_id:
        return "Weapon & melee"
    if not name:
        return "Other"
    if name in overrides:
        return overrides[name]
    low = name.lower()
    if low.startswith("upgrade_"):
        return "Items"
    if "weapon" in low or "melee" in low:
        return "Weapon & melee"
    if low.startswith("ability_"):
        return "Kit abilities & passives"
    return "Other"


# --------------------------------------------------------------------------- #
# Names
# --------------------------------------------------------------------------- #
def load_names():
    """Hero and ability/item names from boon-data (downloaded on first use)."""
    import boon

    try:
        heroes = boon.hero_names()
        abilities = boon.ability_names()
        display = boon.ability_display_names()
    except Exception as exc:  # offline / catalog problem: fall back to raw ids
        print(f"warning: could not load name catalog ({exc}); using raw ids", file=sys.stderr)
        heroes, abilities, display = {}, {}, {}
    return heroes, abilities, display


def pretty(internal: str | None, ability_id: int, display: dict[str, str]) -> str:
    if internal and internal in display:
        return display[internal]
    if internal:
        return internal
    return "Weapon / melee" if not ability_id else f"id {ability_id}"


# --------------------------------------------------------------------------- #
# Time helpers
# --------------------------------------------------------------------------- #
def add_match_seconds(df: pl.DataFrame, demo, tick_col: str = "tick") -> pl.DataFrame:
    """Add `t` (match-clock seconds, pauses excluded) by converting unique ticks."""
    ticks = df.get_column(tick_col).unique().to_list()
    mapping = {}
    for tk in ticks:
        sec = demo.tick_to_match_seconds(int(tk))
        mapping[tk] = float(sec) if sec is not None else float("nan")
    return df.with_columns(
        pl.col(tick_col).replace_strict(mapping, default=None, return_dtype=pl.Float64).alias("t")
    ).filter(pl.col("t").is_not_null() & pl.col("t").is_not_nan() & (pl.col("t") >= 0))


def bucketize(df: pl.DataFrame, col: str = "t", size: int = BUCKET_SECONDS) -> pl.DataFrame:
    return df.with_columns(((pl.col(col) // size) * size).cast(pl.Int64).alias("bucket"))


# --------------------------------------------------------------------------- #
# Series builders (pure functions on DataFrames: easy to test)
# --------------------------------------------------------------------------- #
def stacked_series(rows: pl.DataFrame, n_buckets: int, size: int) -> dict:
    """rows: columns bucket, source, category, value  ->  chart-ready dict."""
    series = []
    totals = {c: 0.0 for c in CATEGORIES}
    if rows.height:
        agg = rows.group_by(["source", "category", "internal", "bucket"]).agg(pl.col("value").sum())
        for (source, category, internal), g in agg.group_by(["source", "category", "internal"], maintain_order=True):
            vals = [0.0] * n_buckets
            for b, v in zip(g["bucket"].to_list(), g["value"].to_list()):
                idx = int(b // size)
                if 0 <= idx < n_buckets:
                    vals[idx] += float(v)
            total = sum(vals)
            totals[category] = totals.get(category, 0.0) + total
            series.append({"name": source, "internal": internal, "category": category, "values": vals, "total": total})
    series.sort(key=lambda s: (-CATEGORIES.index(s["category"]) if s["category"] in CATEGORIES else 0, -s["total"]))
    return {"series": series, "totals": totals}


def damage_rows(dmg: pl.DataFrame, hero_id: int, abilities, display, overrides, include_non_hero: bool):
    d = dmg.filter(pl.col("attacker_hero_id") == hero_id)
    if not include_non_hero:
        d = d.filter(pl.col("victim_hero_id") != 0)
    out = []
    for ability_id, bucket, value in d.group_by(["ability_id", "bucket"]).agg(pl.col("damage").sum()).iter_rows():
        internal = abilities.get(int(ability_id))
        out.append({
            "bucket": bucket,
            "source": pretty(internal, int(ability_id), display),
            "category": classify(int(ability_id), internal, overrides),
            "internal": internal or "",
            "value": float(value),
        })
    return pl.DataFrame(out, schema={"bucket": pl.Int64, "source": pl.Utf8, "category": pl.Utf8, "internal": pl.Utf8, "value": pl.Float64})


def negation_series(dmg: pl.DataFrame, hero_id: int, n_buckets: int, size: int) -> dict:
    """Realised mitigation on hits this hero took, by bucket."""
    d = dmg.filter(pl.col("victim_hero_id") == hero_id)
    mitigated = [0.0] * n_buckets
    absorbed = [0.0] * n_buckets
    taken = [0.0] * n_buckets
    if d.height:
        d = d.with_columns(
            (pl.col("pre_damage") - pl.col("damage")).clip(lower_bound=0).alias("mit"),
            pl.col("damage_absorbed").fill_null(0.0).alias("abs"),
        )
        for b, mit, ab, tk in d.group_by("bucket").agg(
            pl.col("mit").sum(), pl.col("abs").sum(), pl.col("damage").sum()
        ).iter_rows():
            idx = int(b // size)
            if 0 <= idx < n_buckets:
                mitigated[idx], absorbed[idx], taken[idx] = float(mit), float(ab), float(tk)
    return {"mitigated": mitigated, "absorbed": absorbed, "taken": taken}


def resist_timeline(mods: pl.DataFrame | None, hero_id: int, n_buckets: int, size: int) -> dict:
    """Cumulative permanent resist bonuses at the end of each bucket."""
    out = {"bullet_resist": [0.0] * n_buckets, "spirit_resist": [0.0] * n_buckets}
    if mods is None or mods.height == 0:
        return out
    m = mods.filter((pl.col("hero_id") == hero_id) & pl.col("stat_type").is_in(list(out)))
    for stat in out:
        s = m.filter(pl.col("stat_type") == stat).sort("t")
        events = list(zip(s["t"].to_list(), s["amount"].to_list()))
        running, i = 0.0, 0
        for b in range(n_buckets):
            end = (b + 1) * size
            while i < len(events) and events[i][0] < end:
                running += events[i][1]
                i += 1
            out[stat][b] = running
    return out


def healing_rows(heal: pl.DataFrame | None, hero_id: int, size: int, display, overrides) -> pl.DataFrame:
    schema = {"bucket": pl.Int64, "source": pl.Utf8, "category": pl.Utf8, "internal": pl.Utf8, "value": pl.Float64}
    if heal is None or heal.height == 0:
        return pl.DataFrame(schema=schema)
    h = heal.filter((pl.col("target_hero_id") == hero_id) & (pl.col("amount") > 0))
    rows = []
    for src, stat, start, amount in h.select("source_name", "stat_type", "interval_start_s", "amount").iter_rows():
        src = src or "unknown"
        rows.append({
            "bucket": int(max(start, 0) // size) * size,
            "source": f"{display.get(src, src)} ({stat})" if stat and stat != "healing" else display.get(src, src),
            "category": classify(1, src, overrides),
            "internal": src if src != "unknown" else "",
            "value": float(amount),
        })
    return pl.DataFrame(rows, schema=schema)


# --------------------------------------------------------------------------- #
# Build report data
# --------------------------------------------------------------------------- #
def build_report(demo, overrides: dict[str, str], size: int = BUCKET_SECONDS, include_non_hero: bool = False) -> dict:
    heroes, abilities, display = load_names()

    players = demo.players
    dmg = bucketize(add_match_seconds(demo.damage, demo), size=size)

    mods = None
    try:
        mods = add_match_seconds(demo.stat_modifier_events, demo)
    except Exception as exc:
        print(f"note: no stat modifier events ({exc})", file=sys.stderr)

    heal, heal_note = None, None
    try:
        heal = demo.summary()["healing"]
    except Exception as exc:
        heal_note = f"Healing by source is unavailable in this replay ({type(exc).__name__})."

    last_t = float(dmg["t"].max()) if dmg.height else 0.0
    n_buckets = int(last_t // size) + 1

    report = {
        "bucket_seconds": size,
        "n_buckets": n_buckets,
        "match_id": str(getattr(demo, "match_id", "") or ""),
        "heal_note": heal_note,
        "categories": list(CATEGORIES),
        "heroes": [],
    }
    for row in players.iter_rows(named=True):
        hid = int(row["hero_id"])
        hero = {
            "hero_id": hid,
            "hero": heroes.get(hid, f"Hero {hid}"),
            "player": row["player_name"],
            "team": int(row["team_num"]),
            "damage": stacked_series(damage_rows(dmg, hid, abilities, display, overrides, include_non_hero), n_buckets, size),
            "healing": stacked_series(healing_rows(heal, hid, size, display, overrides), n_buckets, size),
            "negation": {**negation_series(dmg, hid, n_buckets, size), **resist_timeline(mods, hid, n_buckets, size)},
        }
        report["heroes"].append(hero)
    return report


def list_sources(demo) -> None:
    _, abilities, display = load_names()
    d = demo.damage.filter(pl.col("attacker_hero_id") != 0)
    seen = d.group_by("ability_id").agg(pl.col("damage").sum().alias("total")).sort("total", descending=True)
    for aid, total in seen.iter_rows():
        name = abilities.get(int(aid))
        print(f"{int(total):>9}  {classify(int(aid), name, {}):<26} {name or '(none)'}")


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #
def render_html(report: dict, template_path: Path) -> str:
    html = template_path.read_text(encoding="utf-8")
    return html.replace("/*__DATA__*/null", json.dumps(report))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Per-hero damage / healing / negation source breakdown from a Deadlock replay")
    ap.add_argument("demo", help="path to a .dem replay")
    ap.add_argument("-o", "--output", default="report.html")
    ap.add_argument("--bucket", type=int, default=BUCKET_SECONDS, help="seconds per graph bucket (default 30)")
    ap.add_argument("--include-non-hero", action="store_true", help="count damage to troopers, objectives, neutrals too")
    ap.add_argument("--overrides", help="JSON file mapping internal names to a category")
    ap.add_argument("--list-sources", action="store_true", help="print damage sources and their category, then exit")
    args = ap.parse_args(argv)

    from boon import Demo

    demo = Demo(args.demo, preload=False)
    demo.load("damage")

    if args.list_sources:
        list_sources(demo)
        return 0

    overrides = json.loads(Path(args.overrides).read_text()) if args.overrides else {}
    report = build_report(demo, overrides, args.bucket, args.include_non_hero)
    template = Path(__file__).with_name("report_template.html")
    Path(args.output).write_text(render_html(report, template), encoding="utf-8")
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
