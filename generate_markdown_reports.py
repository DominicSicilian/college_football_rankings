"""Generate the git-visible markdown reports for the repo UI.

Writes three artifacts from the newest data in ``data_exports/``:

* ``RANKINGS.md``    - the latest SPI rankings release (top 25 + full FBS + conferences)
* ``PREDICTIONS.md`` - every team's full-season schedule outlook (actual + projected)
* ``README.md``      - refreshes the embedded Top 25 block between marker comments

Run it after ``rankings.py`` / ``predict_upcoming_matchups.py`` so the markdown
always matches the newest CSV exports.
"""

import argparse
import csv
import datetime as dt
import glob
import os
import re
import unicodedata
from typing import Dict, List, Optional, Tuple

from model_config import clamp_win_prob_pct

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_EXPORTS_DIR = os.path.join(BASE_DIR, "data_exports")
PREDICTIONS_DIR = os.path.join(DATA_EXPORTS_DIR, "predictions")

RANKINGS_MD = os.path.join(BASE_DIR, "RANKINGS.md")
PREDICTIONS_MD = os.path.join(BASE_DIR, "PREDICTIONS.md")
UPCOMING_MD = os.path.join(BASE_DIR, "UPCOMING.md")
PLAYOFF_MD = os.path.join(BASE_DIR, "PLAYOFF_PICTURE.md")
README_MD = os.path.join(BASE_DIR, "README.md")

README_TOP25_START = "<!-- BEGIN:TOP25 -->"
README_TOP25_END = "<!-- END:TOP25 -->"

CONFERENCE_DISPLAY = {
    "acc": "ACC",
    "american": "American",
    "american athletic": "American",
    "big 12": "Big 12",
    "big ten": "Big Ten",
    "conference usa": "Conference USA",
    "fbs independents": "FBS Independents",
    "independent": "FBS Independents",
    # Independents are ranked as their own single-team conferences (keyed by
    # school name), so fix the casing for the ones title() gets wrong.
    "uconn": "UConn",
    "umass": "UMass",
    "notre dame": "Notre Dame",
    "mid-american": "Mid-American",
    "mountain west": "Mountain West",
    "pac-12": "Pac-12",
    "sec": "SEC",
    "sun belt": "Sun Belt",
}

POWER_CONFERENCES = ["sec", "big ten", "big 12", "acc"]


# ----------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------

def slugify(value: str) -> str:
    ascii_value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    ascii_value = re.sub(r"[^A-Za-z0-9]+", "-", ascii_value).strip("-").lower()
    return ascii_value or "team"


def conference_label(raw: str) -> str:
    key = (raw or "").strip().lower()
    return CONFERENCE_DISPLAY.get(key, (raw or "Unknown").title())


def to_float(value, default: Optional[float] = None) -> Optional[float]:
    try:
        if value is None or str(value).strip() == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def to_int(value, default: Optional[int] = None) -> Optional[int]:
    result = to_float(value, None)
    return default if result is None else int(result)


def read_csv(path: str) -> List[Dict[str, str]]:
    if not path or not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def format_date(raw: str) -> str:
    if not raw:
        return "TBD"
    text = str(raw).strip().replace("Z", "+00:00")
    for candidate in (text, text.split("T")[0], text.split(" ")[0]):
        try:
            return dt.datetime.fromisoformat(candidate).strftime("%b %d")
        except ValueError:
            continue
    return str(raw)[:10]


# ----------------------------------------------------------------------------
# locating the newest exports
# ----------------------------------------------------------------------------

def latest_rankings_file(year: int) -> Optional[str]:
    """Newest rankings release for ``year``: postseason > weekly > preseason > season."""
    candidates = []
    for path in glob.glob(os.path.join(DATA_EXPORTS_DIR, "spi_rankings_*.csv")):
        base = os.path.basename(path)
        if "detailed" in base.lower() or str(year) not in base:
            continue
        candidates.append(path)

    if not candidates:
        return None

    def rank_key(path: str) -> Tuple[int, int, float]:
        base = os.path.basename(path)
        tier, week = 0, 0
        if re.match(rf"spi_rankings_{year}_post_w(\d+)\.csv$", base):
            tier, week = 5, int(re.findall(r"post_w(\d+)", base)[0])
        elif re.match(rf"spi_rankings_{year}_w(\d+)\.csv$", base):
            tier, week = 4, int(re.findall(r"_w(\d+)", base)[0])
        elif base == f"spi_rankings_final_{year}.csv":
            tier = 3
        elif base == f"spi_rankings_{year}.csv":
            tier = 2
        elif base == f"spi_rankings_preseason_{year}.csv":
            tier = 1
        return (tier, week, os.path.getmtime(path))

    best = max(candidates, key=rank_key)
    return best if rank_key(best)[0] > 0 else None


DEFAULT_MIN_PLAYED_PCT = 90.0


def played_pct(rows: List[Dict]) -> float:
    """Share of ranked teams that have played at least one game."""
    if not rows:
        return 0.0
    played = sum(1 for r in rows if (r["wins"] or 0) + (r["losses"] or 0) >= 1)
    return 100.0 * played / len(rows)


def resolve_rankings_source(year: int, min_played_pct: float) -> Tuple[str, str, Dict]:
    """Pick which rankings release to publish.

    A one-week sample produces a mathematically correct but useless board, so an
    in-season release is only published once at least ``min_played_pct`` of teams
    have played a game. Below that we fall back to the preseason release, which
    already carries the prior season forward through the SOR component.
    """
    newest = latest_rankings_file(year)
    if not newest:
        raise SystemExit(f"No spi_rankings_*.csv found for {year} in {DATA_EXPORTS_DIR}")

    label = snapshot_label(newest)
    preseason_path = os.path.join(DATA_EXPORTS_DIR, f"spi_rankings_preseason_{year}.csv")

    if label == f"preseason_{year}":
        return newest, label, {"gated": False, "pct": None, "threshold": min_played_pct}

    pct = played_pct(rankings_rows(newest))
    if pct < min_played_pct and os.path.exists(preseason_path):
        return (
            preseason_path,
            f"preseason_{year}",
            {
                "gated": True,
                "pct": pct,
                "threshold": min_played_pct,
                "held_back": release_title(label, year),
                "held_back_file": os.path.basename(newest),
            },
        )

    return newest, label, {"gated": False, "pct": pct, "threshold": min_played_pct}


def gate_banner(gate: Dict, year: int) -> List[str]:
    if gate.get("gated"):
        return [
            "> [!NOTE]",
            f"> **Showing preseason rankings.** Only {gate['pct']:.0f}% of teams have played a",
            f"> game so far, below the {gate['threshold']:.0f}% threshold needed for a meaningful",
            f"> in-season board. The computed `{gate['held_back_file']}` release "
            f"({gate['held_back']}) is",
            "> held back until enough of the season is on the field. Preseason SPI already carries",
            "> last season forward through its Strength of Record component.",
            "",
        ]
    if gate.get("pct") is not None:
        return [
            f"> [!NOTE]",
            f"> Computed from games played this season — {gate['pct']:.0f}% of teams have played.",
            "",
        ]
    return []


def snapshot_label(rankings_path: str) -> str:
    base = os.path.basename(rankings_path)[: -len(".csv")]
    return base[len("spi_rankings_") :] if base.startswith("spi_rankings_") else base


def release_title(label: str, year: int) -> str:
    if label == f"preseason_{year}":
        return "Preseason"
    if label == f"final_{year}":
        return "Final"
    if label == str(year):
        return "Season To Date"
    post = re.match(rf"{year}_post_w(\d+)$", label)
    if post:
        return f"Postseason Week {post.group(1)}"
    week = re.match(rf"{year}_w(\d+)$", label)
    if week:
        return f"Week {week.group(1)}"
    return label.replace("_", " ").title()


def conference_rankings_file(label: str) -> Optional[str]:
    path = os.path.join(DATA_EXPORTS_DIR, f"conference_rankings_{label}.csv")
    return path if os.path.exists(path) else None


def historical_predictions_file(year: int) -> Optional[str]:
    """Newest spi_game_predictions_*.csv whose year range covers ``year``."""
    matches = []
    for path in glob.glob(os.path.join(PREDICTIONS_DIR, "spi_game_predictions_*.csv")):
        found = re.findall(r"spi_game_predictions_(\d{4})_(\d{4})\.csv$", os.path.basename(path))
        if not found:
            continue
        start, end = int(found[0][0]), int(found[0][1])
        if start <= year <= end:
            matches.append((end - start, os.path.getmtime(path), path))
    if not matches:
        return None
    # Prefer the tightest year range, then the freshest file.
    return min(matches, key=lambda item: (item[0], -item[1]))[2]


def upcoming_predictions_file(year: int) -> Optional[str]:
    for name in (
        f"upcoming_spi_predictions_{year}_all_pending.csv",
        f"upcoming_spi_predictions_{year}_next_week.csv",
    ):
        path = os.path.join(PREDICTIONS_DIR, name)
        if os.path.exists(path):
            return path
    return None


# ----------------------------------------------------------------------------
# schedule assembly
# ----------------------------------------------------------------------------

def game_key(week, home: str, away: str) -> Tuple:
    return (to_int(week, -1), (home or "").strip().lower(), (away or "").strip().lower())


def load_completed_games(year: int) -> Tuple[List[Dict], Optional[str]]:
    path = historical_predictions_file(year)
    games = []
    for row in read_csv(path):
        if to_int(row.get("year"), -1) != year:
            continue
        home_points = to_float(row.get("home_points"))
        away_points = to_float(row.get("away_points"))
        if home_points is None or away_points is None:
            continue
        games.append(
            {
                "status": "final",
                "week": to_int(row.get("week"), 0),
                "season_type": (row.get("season_type") or "regular").strip(),
                "start_date": row.get("start_date", ""),
                "home_team": (row.get("home_team") or "").strip(),
                "away_team": (row.get("away_team") or "").strip(),
                "home_points": home_points,
                "away_points": away_points,
                "actual_winner": (row.get("actual_winner") or "").strip(),
                "predicted_winner": (row.get("predicted_winner") or "").strip(),
                "home_win_prob": clamp_win_prob_pct(
                    to_float(
                        row.get("home_win_prob_home_adj_pct") or row.get("home_win_prob_pure_pct")
                    )
                ),
                "away_win_prob": clamp_win_prob_pct(
                    to_float(
                        row.get("away_win_prob_home_adj_pct") or row.get("away_win_prob_pure_pct")
                    )
                ),
                "neutral_site": False,
                "notes": (row.get("notes") or "").strip(),
            }
        )
    return games, path


def load_pending_games(year: int) -> Tuple[List[Dict], Optional[str]]:
    path = upcoming_predictions_file(year)
    games = []
    for row in read_csv(path):
        games.append(
            {
                "status": "projected",
                "week": to_int(row.get("week"), 0),
                "season_type": (row.get("season_type") or "regular").strip(),
                "start_date": row.get("start_date", ""),
                "home_team": (row.get("home_team") or "").strip(),
                "away_team": (row.get("away_team") or "").strip(),
                "home_points": None,
                "away_points": None,
                "actual_winner": "",
                "predicted_winner": (row.get("predicted_winner") or "").strip(),
                # Same precedence the dashboard uses in prepare_upcoming_frame().
                "home_win_prob": clamp_win_prob_pct(
                    to_float(row.get("home_win_prob_home_adj_pct"))
                    if to_float(row.get("home_win_prob_home_adj_pct")) is not None
                    else to_float(row.get("home_win_prob_pct"))
                ),
                "away_win_prob": clamp_win_prob_pct(
                    to_float(row.get("away_win_prob_home_adj_pct"))
                    if to_float(row.get("away_win_prob_home_adj_pct")) is not None
                    else to_float(row.get("away_win_prob_pct"))
                ),
                "neutral_site": str(row.get("neutral_site", "")).strip().lower() == "true",
                "notes": (row.get("notes") or "").strip(),
            }
        )
    return games, path


def season_games_file(year: int) -> Optional[str]:
    path = os.path.join(DATA_EXPORTS_DIR, f"season_games_{year}.csv")
    return path if os.path.exists(path) else None


def load_season_games(year: int) -> Tuple[List[Dict], Optional[str]]:
    """Every game on the season schedule, played or not.

    This is the authoritative game list. The prediction exports cannot serve
    that role: upcoming_spi_predictions drops games once they are played, and
    spi_game_predictions only contains games the backtest has scored (which
    needs a completed-week snapshot). A game that has been played while its
    week is still in progress is in neither file -- USC beating San Jose State
    in week 1 while the week 1 Fresno State game is still upcoming is exactly
    that case -- so building schedules from those two sources silently drops it.
    """
    path = season_games_file(year)
    games = []
    for row in read_csv(path):
        home_points = to_float(row.get("home_points"))
        away_points = to_float(row.get("away_points"))
        final = home_points is not None and away_points is not None
        games.append(
            {
                "status": "final" if final else "projected",
                "week": to_int(row.get("week"), 0),
                "season_type": (row.get("season_type") or "regular").strip(),
                "start_date": row.get("start_date", ""),
                "home_team": (row.get("home_team") or "").strip(),
                "away_team": (row.get("away_team") or "").strip(),
                "home_points": home_points,
                "away_points": away_points,
                "actual_winner": "",
                "predicted_winner": "",
                "home_win_prob": None,
                "away_win_prob": None,
                "neutral_site": str(row.get("neutral_site", "")).strip().lower() == "true",
                "notes": (row.get("notes") or "").strip(),
            }
        )
    return games, path


def build_team_schedules(year: int) -> Tuple[Dict[str, List[Dict]], Dict[str, Optional[str]]]:
    completed, completed_path = load_completed_games(year)
    pending, pending_path = load_pending_games(year)
    season, season_path = load_season_games(year)

    merged: Dict[Tuple, Dict] = {}

    if season:
        # Start from the full schedule, then layer prediction data onto it.
        for game in season:
            merged[game_key(game["week"], game["home_team"], game["away_team"])] = game

        for source in (pending, completed):
            for game in source:
                key = game_key(game["week"], game["home_team"], game["away_team"])
                target = merged.get(key)
                if target is None:
                    merged[key] = game
                    continue
                # Keep the schedule's own result; borrow the model's numbers.
                for field in ("home_win_prob", "away_win_prob", "predicted_winner"):
                    if target.get(field) in (None, "") and game.get(field) not in (None, ""):
                        target[field] = game[field]
    else:
        # No schedule export available -- fall back to the prediction artifacts.
        for game in pending:
            merged[game_key(game["week"], game["home_team"], game["away_team"])] = game
        for game in completed:
            merged[game_key(game["week"], game["home_team"], game["away_team"])] = game

    schedules: Dict[str, List[Dict]] = {}
    for game in merged.values():
        for team, opponent, is_home in (
            (game["home_team"], game["away_team"], True),
            (game["away_team"], game["home_team"], False),
        ):
            if not team:
                continue
            win_prob = game["home_win_prob"] if is_home else game["away_win_prob"]
            if game["status"] == "final":
                team_points = game["home_points"] if is_home else game["away_points"]
                opp_points = game["away_points"] if is_home else game["home_points"]
                if team_points > opp_points:
                    result = "W"
                elif team_points < opp_points:
                    result = "L"
                else:
                    result = "T"
                score = f"{team_points:.0f}-{opp_points:.0f}"
            elif (game["predicted_winner"] or "").strip():
                result = "W" if game["predicted_winner"].strip() == team else "L"
                score = ""
            elif win_prob is not None:
                result = "W" if win_prob >= 50.0 else "L"
                score = ""
            else:
                # Scheduled, but the model has no projection for it yet.
                result = ""
                score = ""

            schedules.setdefault(team, []).append(
                {
                    "week": game["week"],
                    "season_type": game["season_type"],
                    "start_date": game["start_date"],
                    "opponent": opponent,
                    "is_home": is_home,
                    "neutral_site": game["neutral_site"],
                    "status": game["status"],
                    "result": result,
                    "score": score,
                    "win_prob": win_prob,
                    "notes": game["notes"],
                }
            )

    for games in schedules.values():
        games.sort(key=lambda g: (0 if g["season_type"] == "regular" else 1, g["week"], g["start_date"]))

    sources = {"completed": completed_path, "pending": pending_path, "season": season_path}
    return schedules, sources


def summarize_record(games: List[Dict]) -> Dict[str, float]:
    actual_w = sum(1 for g in games if g["status"] == "final" and g["result"] == "W")
    actual_l = sum(1 for g in games if g["status"] == "final" and g["result"] == "L")
    proj_w = sum(1 for g in games if g["status"] == "projected" and g["result"] == "W")
    proj_l = sum(1 for g in games if g["status"] == "projected" and g["result"] == "L")
    unprojected = sum(1 for g in games if g["status"] == "projected" and not g["result"])
    expected_wins = float(actual_w)
    for g in games:
        if g["status"] == "projected" and g["win_prob"] is not None:
            expected_wins += g["win_prob"] / 100.0
    return {
        "actual_w": actual_w,
        "actual_l": actual_l,
        "played": actual_w + actual_l,
        "remaining": proj_w + proj_l + unprojected,
        "unprojected": unprojected,
        "proj_w": actual_w + proj_w,
        "proj_l": actual_l + proj_l,
        "expected_wins": expected_wins,
    }


# ----------------------------------------------------------------------------
# markdown rendering
# ----------------------------------------------------------------------------

def md_escape(value: str) -> str:
    return str(value).replace("|", "\\|")


def generated_stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def rankings_rows(rankings_path: str) -> List[Dict]:
    rows = []
    for row in read_csv(rankings_path):
        rows.append(
            {
                "rank": to_int(row.get("rank"), 0),
                "team": (row.get("team") or "").strip(),
                "conference": (row.get("conference") or "").strip(),
                "wins": to_int(row.get("wins"), 0),
                "losses": to_int(row.get("losses"), 0),
                "spi": to_float(row.get("SPI"), 0.0),
                "n_adj": to_float(row.get("N_adj"), 0.0),
                "sor_adj": to_float(row.get("SOR_adj"), 0.0),
            }
        )
    rows.sort(key=lambda r: r["rank"])
    return rows


def render_top25_table(rows: List[Dict]) -> str:
    lines = [
        "| # | Team | Conf | Record | SPI | Nature | SOR |",
        "|---:|:---|:---|:---:|---:|---:|---:|",
    ]
    for row in rows[:25]:
        lines.append(
            "| {rank} | **{team}** | {conf} | {w}-{l} | {spi:.2f} | {n:.3f} | {sor:.3f} |".format(
                rank=row["rank"],
                team=md_escape(row["team"]),
                conf=md_escape(conference_label(row["conference"])),
                w=row["wins"],
                l=row["losses"],
                spi=row["spi"],
                n=row["n_adj"],
                sor=row["sor_adj"],
            )
        )
    return "\n".join(lines)


def render_full_rankings_table(rows: List[Dict]) -> str:
    lines = [
        "| # | Team | Conference | Record | SPI | Nature (N_adj) | SOR (SOR_adj) |",
        "|---:|:---|:---|:---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            "| {rank} | {team} | {conf} | {w}-{l} | {spi:.2f} | {n:.3f} | {sor:.3f} |".format(
                rank=row["rank"],
                team=md_escape(row["team"]),
                conf=md_escape(conference_label(row["conference"])),
                w=row["wins"],
                l=row["losses"],
                spi=row["spi"],
                n=row["n_adj"],
                sor=row["sor_adj"],
            )
        )
    return "\n".join(lines)


def render_conference_table(rows: List[Dict], conf_path: Optional[str]) -> str:
    by_conf: Dict[str, List[Dict]] = {}
    for row in rows:
        by_conf.setdefault(row["conference"].strip().lower(), []).append(row)

    conf_meta = {}
    for row in read_csv(conf_path):
        conf_meta[(row.get("name") or "").strip().lower()] = row

    table = []
    for conf, teams in by_conf.items():
        ranks = [t["rank"] for t in teams if t["rank"]]
        spis = [t["spi"] for t in teams]
        meta = conf_meta.get(conf, {})
        table.append(
            {
                "conference": conference_label(conf),
                "teams": len(teams),
                "avg_spi": sum(spis) / len(spis) if spis else 0.0,
                "best_rank": min(ranks) if ranks else 0,
                "top25": sum(1 for r in ranks if r <= 25),
                "cvc": "{}-{}".format(
                    to_int(meta.get("cvc_wins"), 0) or 0, to_int(meta.get("cvc_losses"), 0) or 0
                )
                if meta
                else "-",
                # conf_index encodes the authoritative conference ranking
                # (1 - position/num_confs), so sorting by it reproduces the
                # cross-conf win% order used everywhere else and keeps this
                # table consistent with the Team Strength "Conf Rank" column.
                "conf_index": to_float(meta.get("conf_index"), -1.0) if meta else -1.0,
                "cvc_perc": to_float(meta.get("cvc_perc"), -1.0) if meta else -1.0,
            }
        )
    # Rank by conference strength (cross-conf win%), NOT by average member SPI.
    # Average SPI let a one-team conference (an independent) float to the top on
    # a single elite team; win% keeps the ranking honest.
    table.sort(key=lambda c: (-c["conf_index"], -c["cvc_perc"], -c["avg_spi"]))

    lines = [
        "| # | Conference | Teams | Avg SPI | Top-25 Teams | Best Rank | Cross-Conf W-L |",
        "|---:|:---|---:|---:|---:|---:|:---:|",
    ]
    for idx, conf in enumerate(table, start=1):
        lines.append(
            "| {i} | {name} | {teams} | {avg:.2f} | {top} | {best} | {cvc} |".format(
                i=idx,
                name=md_escape(conf["conference"]),
                teams=conf["teams"],
                avg=conf["avg_spi"],
                top=conf["top25"],
                best=conf["best_rank"],
                cvc=conf["cvc"],
            )
        )
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# SOR / Nature / opponent-strength detail tables
# ----------------------------------------------------------------------------

def support_file(label: str, prefix: str) -> Optional[str]:
    """Locate a per-release support export (team_standings/nature_stats/…)."""
    path = os.path.join(DATA_EXPORTS_DIR, f"{prefix}_{label}.csv")
    return path if os.path.exists(path) else None


def parse_label_week(label: str, year: int) -> Tuple[Optional[int], bool]:
    """Return (regular-season week cap, is_postseason) parsed from a release label."""
    post = re.match(rf"{year}_post_w(\d+)$", label)
    if post:
        return int(post.group(1)), True
    week = re.match(rf"{year}_w(\d+)$", label)
    if week:
        return int(week.group(1)), False
    return None, False


def load_team_standings(label: str) -> Dict[str, Dict]:
    """team -> {overall_index, standing_index, conf_index, conference} for the release."""
    out: Dict[str, Dict] = {}
    for r in read_csv(support_file(label, "team_standings") or ""):
        team = (r.get("team") or "").strip()
        if not team:
            continue
        out[team] = {
            "conference": (r.get("conference") or "").strip(),
            "overall_index": to_float(r.get("overall_index"), 0.0),
            "standing_index": to_float(r.get("standing_index"), 0.0),
            "conf_index": to_float(r.get("conf_index"), 0.0),
            "conf_wins": to_int(r.get("conf_wins"), 0),
            "conf_losses": to_int(r.get("conf_losses"), 0),
        }
    return out


def load_nature_margins(label: str) -> Dict[str, float]:
    """team -> average scoring margin (points/game) from the Nature export."""
    out: Dict[str, float] = {}
    for r in read_csv(support_file(label, "nature_stats") or ""):
        team = (r.get("team") or "").strip()
        if team:
            out[team] = to_float(r.get("ave_margin"), 0.0)
    return out


def compute_best_worst(
    year: int, label: str, standings: Dict[str, Dict]
) -> Dict[str, Dict]:
    """Per team, the highest-value win and highest-penalty loss by opponent strength.

    Mirrors the SOR accumulation exactly: a win contributes +overall_index of the
    opponent, a loss contributes (overall_index - 1). Best win = win over the
    strongest opponent; worst loss = loss to the weakest opponent.
    """
    games_path = os.path.join(DATA_EXPORTS_DIR, f"season_games_{year}.csv")
    week_cap, is_post = parse_label_week(label, year)
    result: Dict[str, Dict] = {}

    def oidx(team: str) -> float:
        return standings.get(team, {}).get("overall_index", 0.0)

    per_team: Dict[str, Dict[str, List[Tuple[str, float]]]] = {}
    for r in read_csv(games_path):
        st = (r.get("season_type") or "").strip()
        if st == "regular":
            if week_cap is not None and to_int(r.get("week"), 0) > week_cap:
                continue
        elif st == "postseason":
            if not is_post:
                continue
        hp, ap = r.get("home_points"), r.get("away_points")
        if hp in (None, "", "None") or ap in (None, "", "None"):
            continue
        hp, ap = to_int(hp, 0), to_int(ap, 0)
        home, away = (r.get("home_team") or "").strip(), (r.get("away_team") or "").strip()
        for team, opp, won in ((home, away, hp > ap), (away, home, ap > hp)):
            if team not in standings:
                continue
            bucket = per_team.setdefault(team, {"W": [], "L": []})
            bucket["W" if won else "L"].append((opp, oidx(opp)))

    for team, bucket in per_team.items():
        best = max(bucket["W"], key=lambda x: x[1]) if bucket["W"] else None
        worst = min(bucket["L"], key=lambda x: x[1]) if bucket["L"] else None
        result[team] = {
            "best_win": (best[0], best[1]) if best else None,            # impact = +overall_index
            "worst_loss": (worst[0], worst[1] - 1.0) if worst else None,  # impact = overall_index - 1
        }
    return result


def render_sor_table(rows: List[Dict], bestworst: Dict[str, Dict]) -> str:
    lines = [
        "| # | Team | Conf | Record | SOR | Best Win (opp strength) | Worst Loss (penalty) |",
        "|---:|:---|:---|:---:|---:|:---|:---|",
    ]
    ranked = sorted(rows, key=lambda r: -r["sor_adj"])
    for i, row in enumerate(ranked, start=1):
        bw = bestworst.get(row["team"], {})
        best = bw.get("best_win")
        worst = bw.get("worst_loss")
        best_cell = f"{md_escape(best[0])} ({best[1]:+.3f})" if best else "—"
        worst_cell = f"{md_escape(worst[0])} ({worst[1]:+.3f})" if worst else "—"
        lines.append(
            "| {i} | {team} | {conf} | {w}-{l} | {sor:.3f} | {best} | {worst} |".format(
                i=i,
                team=md_escape(row["team"]),
                conf=md_escape(conference_label(row["conference"])),
                w=row["wins"],
                l=row["losses"],
                sor=row["sor_adj"],
                best=best_cell,
                worst=worst_cell,
            )
        )
    return "\n".join(lines)


def render_nature_table(rows: List[Dict], margins: Dict[str, float]) -> str:
    lines = [
        "| # | Team | Conf | Record | Nature | Avg Margin |",
        "|---:|:---|:---|:---:|---:|---:|",
    ]
    ranked = sorted(rows, key=lambda r: -r["n_adj"])
    for i, row in enumerate(ranked, start=1):
        margin = margins.get(row["team"])
        margin_cell = f"{margin:+.1f}" if margin is not None else "—"
        lines.append(
            "| {i} | {team} | {conf} | {w}-{l} | {nat:.3f} | {margin} |".format(
                i=i,
                team=md_escape(row["team"]),
                conf=md_escape(conference_label(row["conference"])),
                w=row["wins"],
                l=row["losses"],
                nat=row["n_adj"],
                margin=margin_cell,
            )
        )
    return "\n".join(lines)


def render_opponent_strength_table(standings: Dict[str, Dict]) -> str:
    teams = [dict(info, team=name) for name, info in standings.items()]
    # Conference rank from the distinct conference strength coefficients.
    conf_rank = {
        conf: i + 1
        for i, (conf, _ci) in enumerate(
            sorted({(t["conference"], t["conf_index"]) for t in teams}, key=lambda x: -x[1])
        )
    }
    # Team rank within its own conference by within-conference coefficient.
    within_rank: Dict[str, int] = {}
    by_conf: Dict[str, List[Dict]] = {}
    for t in teams:
        by_conf.setdefault(t["conference"], []).append(t)
    for conf, members in by_conf.items():
        for i, t in enumerate(sorted(members, key=lambda x: -x["standing_index"]), start=1):
            within_rank[t["team"]] = i

    lines = [
        "| # | Team | Conf | Conf Rank | Conf Strength | Team Rank in Conf | Team Strength in Conf | Total Team Strength |",
        "|---:|:---|:---|---:|---:|---:|---:|---:|",
    ]
    for i, t in enumerate(sorted(teams, key=lambda x: -x["overall_index"]), start=1):
        lines.append(
            "| {i} | {team} | {conf} | {cr} | {cc:.3f} | {tr} | {tc:.3f} | {tot:.3f} |".format(
                i=i,
                team=md_escape(t["team"]),
                conf=md_escape(conference_label(t["conference"])),
                cr=conf_rank.get(t["conference"], 0),
                cc=t["conf_index"],
                tr=within_rank.get(t["team"], 0),
                tc=t["standing_index"],
                tot=t["overall_index"],
            )
        )
    return "\n".join(lines)


def build_detail_sections(year: int, label: str, rows: List[Dict]) -> List[str]:
    """SOR / Nature / team-strength sections; empty if support files are absent."""
    standings = load_team_standings(label)
    margins = load_nature_margins(label)
    if not standings and not margins:
        return []

    parts: List[str] = []

    if standings:
        bestworst = compute_best_worst(year, label, standings)
        parts += [
            "## Strength of Record (SOR) — Full FBS",
            "",
            "The résumé axis: who you beat and lost to, weighted by each opponent's strength.",
            "A win adds the opponent's strength rating; a loss subtracts (1 − that rating), so"
            " losing to a weak team hurts most. **Best Win** is the strongest opponent beaten and"
            " **Worst Loss** is the weakest team lost to — each shown with its raw impact on SOR"
            " (opponent-strength units, before normalization). SOR is 65% of SPI.",
            "",
            "<details>",
            f"<summary><b>All {len(rows)} teams by Strength of Record</b></summary>",
            "",
            render_sor_table(rows, bestworst),
            "",
            "</details>",
            "",
        ]

    parts += [
        "## Nature (Quality of Play) — Full FBS",
        "",
        "The on-field axis: how convincingly a team plays, from scoring and efficiency."
        " **Avg Margin** is points per game above/below opponents. Nature is 35% of SPI.",
        "",
        "<details>",
        f"<summary><b>All {len(rows)} teams by Nature</b></summary>",
        "",
        render_nature_table(rows, margins),
        "",
        "</details>",
        "",
    ]

    if standings:
        parts += [
            "## Team Strength Ratings — Full FBS",
            "",
            "Each team's own strength value — the weight SOR then applies to whoever plays them"
            " (as an opponent). It is built **only** from conference standings — a conference"
            " strength coefficient (how the league rates against other leagues) multiplied by a"
            " team's strength within its own conference — and is computed **independently of SPI**."
            " Estimating strength this way, rather than from the ratings themselves, is"
            " what lets SPI be calculated without circular logic (no team's SPI feeds back into"
            " the strength of its opponents).",
            "",
            "`Total Team Strength = Conf Strength × Team Strength in Conf`",
            "",
            "<details>",
            f"<summary><b>All {len(rows)} teams by team strength</b></summary>",
            "",
            render_opponent_strength_table(standings),
            "",
            "</details>",
            "",
        ]

    return parts


def write_rankings_md(year: int, rankings_path: str, rows: List[Dict], label: str, gate: Dict) -> str:
    title = release_title(label, year)
    conf_path = conference_rankings_file(label)

    parts = [
        f"# {year} SPI Rankings — {title}",
        "",
        f"> Auto-generated {generated_stamp()} from `{os.path.relpath(rankings_path, BASE_DIR)}`.",
        "> Do not edit by hand — run `python generate_markdown_reports.py` instead.",
        "",
        f"**Release:** {title} &nbsp;•&nbsp; **Teams ranked:** {len(rows)} &nbsp;•&nbsp; "
        f"[Season Predictions →](PREDICTIONS.md) &nbsp;•&nbsp; [Playoff Picture →](PLAYOFF_PICTURE.md)"
        f" &nbsp;•&nbsp; [Back to README →](README.md)",
        "",
    ] + gate_banner(gate, year) + [
        "SPI blends **Nature** (how good a team looks) and **Strength of Record** (what they have",
        "actually done) into a single 0–100 index. `N_adj` and `SOR_adj` are the normalized",
        "components behind each team's SPI. Full-FBS breakdowns of each component — plus the",
        "[team-strength ratings](#team-strength-ratings--full-fbs) that make SPI"
        " non-circular — are below the main board.",
        "",
        "## Top 25",
        "",
        render_top25_table(rows),
        "",
        "## Full FBS Rankings",
        "",
        "<details open>",
        f"<summary><b>All {len(rows)} ranked teams</b></summary>",
        "",
        render_full_rankings_table(rows),
        "",
        "</details>",
        "",
        "## Conference Strength",
        "",
        render_conference_table(rows, conf_path),
        "",
    ] + build_detail_sections(year, label, rows) + [
        "---",
        "",
        "### Where This Comes From",
        "",
        f"| Field | Value |",
        f"|:---|:---|",
        f"| Season | {year} |",
        f"| Release | {title} |",
        f"| Teams that have played | {gate['pct']:.0f}% |" if gate.get("pct") is not None else "| Teams that have played | n/a (preseason) |",
        f"| In-season gate | held back below {gate['threshold']:.0f}% |" if gate.get("gated") else f"| In-season gate | passed ({gate['threshold']:.0f}% threshold) |",
        f"| Source file | `{os.path.relpath(rankings_path, BASE_DIR)}` |",
        f"| Conference file | `{os.path.relpath(conf_path, BASE_DIR) if conf_path else 'n/a'}` |",
        f"| Generated | {generated_stamp()} |",
        "",
        "Regenerate with:",
        "",
        "```bash",
        f"python rankings.py --year {year}",
        "python generate_markdown_reports.py",
        "```",
        "",
    ]
    body = "\n".join(parts)
    with open(RANKINGS_MD, "w", encoding="utf-8") as f:
        f.write(body)
    return body


def render_team_schedule_table(games: List[Dict], rank_lookup: Dict[str, int]) -> str:
    lines = [
        "| Wk | Date | Opponent | Site | Win Prob | Projection | Result |",
        "|---:|:---|:---|:---:|---:|:---:|:---|",
    ]
    for game in games:
        opponent = game["opponent"]
        opp_rank = rank_lookup.get(opponent)
        opp_label = f"#{opp_rank} {opponent}" if opp_rank else opponent
        if game["neutral_site"]:
            site = "N"
        else:
            site = "H" if game["is_home"] else "A"
        prob = f"{game['win_prob']:.1f}%" if game["win_prob"] is not None else "—"

        if game["status"] == "final":
            projection = "—"
            outcome = "✅ **W**" if game["result"] == "W" else ("❌ **L**" if game["result"] == "L" else "T")
            result = f"{outcome} {game['score']}".strip()
        elif game["result"] == "W":
            projection = "🟢 **W**"
            result = "_pending_"
        elif game["result"] == "L":
            projection = "🔴 **L**"
            result = "_pending_"
        else:
            projection = "—"
            result = "_pending_"

        lines.append(
            "| {wk} | {date} | {opp} | {site} | {prob} | {proj} | {res} |".format(
                wk=game["week"],
                date=format_date(game["start_date"]),
                opp=md_escape(opp_label),
                site=site,
                prob=prob,
                proj=projection,
                res=result,
            )
        )
    return "\n".join(lines)


def write_predictions_md(
    year: int,
    rows: List[Dict],
    schedules: Dict[str, List[Dict]],
    sources: Dict[str, Optional[str]],
    label: str,
) -> None:
    rank_lookup = {r["team"]: r["rank"] for r in rows}
    conf_lookup = {r["team"]: r["conference"] for r in rows}
    title = release_title(label, year)

    entries = []
    for row in rows:
        games = schedules.get(row["team"], [])
        if not games:
            continue
        summary = summarize_record(games)
        entries.append({"row": row, "games": games, "summary": summary})

    total_games = sum(len(e["games"]) for e in entries) // 2
    played = sum(e["summary"]["played"] for e in entries)
    remaining = sum(e["summary"]["remaining"] for e in entries)

    parts = [
        f"# {year} Season Predictions — Every Team's Projected Schedule",
        "",
        f"> Auto-generated {generated_stamp()} from the newest prediction exports.",
        "> Do not edit by hand — run `python generate_markdown_reports.py` instead.",
        "",
        f"**Ranking basis:** {title} &nbsp;•&nbsp; **Teams:** {len(entries)} &nbsp;•&nbsp; "
        f"[Latest Rankings →](RANKINGS.md) &nbsp;•&nbsp; [Back to README →](README.md)",
        "",
        "Each team below has its full season laid out game by game: completed games show the",
        "actual result, and every remaining game shows the model's win probability and projected",
        "outcome. **Proj. Record** is the straight favorite-picks record; **xWins** sums the win",
        "probabilities for a smoother expected-wins estimate.",
        "",
        "**Legend** — Site: `H` home, `A` away, `N` neutral &nbsp;•&nbsp; "
        "🟢 projected win &nbsp;•&nbsp; 🔴 projected loss &nbsp;•&nbsp; "
        "✅ actual win &nbsp;•&nbsp; ❌ actual loss",
        "",
        "## Projected Final Records",
        "",
        "| # | Team | Conference | Current | Proj. Record | xWins | Played | Remaining |",
        "|---:|:---|:---|:---:|:---:|---:|---:|---:|",
    ]

    for entry in entries:
        row, summary = entry["row"], entry["summary"]
        parts.append(
            "| {rank} | [{team}](#{anchor}) | {conf} | {aw}-{al} | **{pw}-{pl}** | {xw:.1f} | {played} | {rem} |".format(
                rank=row["rank"],
                team=md_escape(row["team"]),
                anchor=slugify(row["team"]) + "-schedule",
                conf=md_escape(conference_label(row["conference"])),
                aw=summary["actual_w"],
                al=summary["actual_l"],
                pw=summary["proj_w"],
                pl=summary["proj_l"],
                xw=summary["expected_wins"],
                played=summary["played"],
                rem=summary["remaining"],
            )
        )

    parts += [
        "",
        "## Team-by-Team Schedules",
        "",
        "Grouped by conference. Click a team to expand its full-season outlook.",
        "",
    ]

    by_conf: Dict[str, List[Dict]] = {}
    for entry in entries:
        by_conf.setdefault(conf_lookup.get(entry["row"]["team"], "").strip().lower(), []).append(entry)

    def conf_sort_key(item):
        conf = item[0]
        power_index = POWER_CONFERENCES.index(conf) if conf in POWER_CONFERENCES else len(POWER_CONFERENCES)
        return (power_index, conference_label(conf))

    for conf, conf_entries in sorted(by_conf.items(), key=conf_sort_key):
        conf_entries.sort(key=lambda e: e["row"]["rank"])
        parts += [
            f'<a id="{slugify(conference_label(conf))}"></a>',
            "",
            f"### {conference_label(conf)}",
            "",
        ]
        for entry in conf_entries:
            row, summary = entry["row"], entry["summary"]
            header = (
                f"#{row['rank']} {row['team']} — "
                f"proj. {summary['proj_w']}-{summary['proj_l']} "
                f"({summary['expected_wins']:.1f} xWins)"
            )
            parts += [
                f'<a id="{slugify(row["team"])}-schedule"></a>',
                "<details>",
                f"<summary><b>{header}</b></summary>",
                "",
                render_team_schedule_table(entry["games"], rank_lookup),
                "",
                "</details>",
                "",
            ]

    parts += [
        "---",
        "",
        "### Where This Comes From",
        "",
        "| Field | Value |",
        "|:---|:---|",
        f"| Season | {year} |",
        f"| Ranking basis | {title} |",
        f"| Games covered | {total_games} ({played // 2} played, {remaining // 2} remaining) |",
        "| Completed-game source | `{}` |".format(
            os.path.relpath(sources["completed"], BASE_DIR) if sources["completed"] else "n/a"
        ),
        "| Pending-game source | `{}` |".format(
            os.path.relpath(sources["pending"], BASE_DIR) if sources["pending"] else "n/a"
        ),
        "| Schedule source | `{}` |".format(
            os.path.relpath(sources["season"], BASE_DIR) if sources.get("season") else "n/a (derived from predictions)"
        ),
        f"| Generated | {generated_stamp()} |",
        "",
        "Regenerate with:",
        "",
        "```bash",
        f"python predict_upcoming_matchups.py --year {year} --all-pending",
        "python generate_markdown_reports.py",
        "```",
        "",
    ]

    with open(PREDICTIONS_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(parts))


def upcoming_week(pending: List[Dict]) -> Optional[int]:
    """The soonest week that still has unplayed games.

    The pending export is regenerated each run with only not-yet-played games,
    so the smallest week number in it is the next slate to preview. A game
    played late in its week keeps that week 'upcoming' until it actually kicks
    off, which is the behavior we want.
    """
    weeks = [g["week"] for g in pending if g.get("week")]
    return min(weeks) if weeks else None


def confidence_of(game: Dict) -> Optional[float]:
    """Win probability the model assigns to the side it picked (50-99.9)."""
    pick = (game.get("predicted_winner") or "").strip()
    if pick and pick == game.get("home_team"):
        return game.get("home_win_prob")
    if pick and pick == game.get("away_team"):
        return game.get("away_win_prob")
    hp, ap = game.get("home_win_prob"), game.get("away_win_prob")
    if hp is None or ap is None:
        return hp if ap is None else ap
    return max(hp, ap)


def write_upcoming_md(year: int, rows: List[Dict], pending: List[Dict], pending_path: Optional[str]) -> Optional[int]:
    rank_lookup = {r["team"]: r["rank"] for r in rows}
    target = upcoming_week(pending)
    week_games = [g for g in pending if g.get("week") == target] if target is not None else []
    week_games.sort(key=lambda g: (g.get("start_date") or "", -(confidence_of(g) or 0)))

    def team_cell(team: str) -> str:
        rk = rank_lookup.get(team)
        return f"#{rk} {md_escape(team)}" if rk else md_escape(team)

    parts = [
        f"# {year} Upcoming Game Predictions",
        "",
        f"> Auto-generated {generated_stamp()} from the newest prediction export.",
        "> Do not edit by hand — run `python generate_markdown_reports.py` instead.",
        "",
        f"**Week {target if target is not None else '?'}** &nbsp;•&nbsp; "
        f"{len(week_games)} games &nbsp;•&nbsp; "
        "[Latest Rankings →](RANKINGS.md) &nbsp;•&nbsp; [Full-Season Predictions →](PREDICTIONS.md)"
        " &nbsp;•&nbsp; [Model Performance →](PERFORMANCE.md) &nbsp;•&nbsp; [Back to README →](README.md)",
        "",
        "Every pending game for the upcoming week, with the model's pick and its win probability.",
        "Ranks are current SPI ranks. Win probabilities are capped at 0.1–99.9%.",
        "",
    ]

    if not week_games:
        pretty = os.path.relpath(pending_path, BASE_DIR) if pending_path else "n/a"
        parts += [
            "> [!NOTE]",
            "> No pending games found — either the season is between slates or the prediction",
            f"> export (`{pretty}`) has no remaining games. This page will fill in on the next run.",
            "",
        ]
    else:
        parts += [
            "| Date | Matchup | Site | Prediction | Win Prob |",
            "|:---|:---|:---:|:---|---:|",
        ]
        for g in week_games:
            home, away = g["home_team"], g["away_team"]
            if g["neutral_site"]:
                site, matchup = "N", f"{team_cell(away)} vs {team_cell(home)}"
            else:
                site, matchup = "@", f"{team_cell(away)} @ {team_cell(home)}"
            conf = confidence_of(g)
            pick = (g.get("predicted_winner") or "").strip() or "—"
            note = f" · _{md_escape(g['notes'])}_" if g.get("notes") else ""
            parts.append(
                "| {date} | {matchup}{note} | {site} | **{pick}** | {conf} |".format(
                    date=format_date(g["start_date"]),
                    matchup=matchup,
                    note=note,
                    site=site,
                    pick=md_escape(pick),
                    conf=f"{conf:.1f}%" if conf is not None else "—",
                )
            )
        parts.append("")
        upsets = [g for g in week_games
                  if (rank_lookup.get(g["predicted_winner"], 999) or 999)
                  > (rank_lookup.get(g["away_team"] if g["predicted_winner"] == g["home_team"] else g["home_team"], 999) or 999)]
        if upsets:
            parts += [
                f"**Model disagrees with the ranking in {len(upsets)} game(s)** "
                "(picks the lower-ranked team):",
                "",
            ]
            for g in sorted(upsets, key=lambda x: x.get("start_date") or ""):
                conf = confidence_of(g)
                parts.append(
                    f"- {format_date(g['start_date'])}: **{md_escape(g['predicted_winner'])}** over "
                    f"{team_cell(g['away_team'] if g['predicted_winner']==g['home_team'] else g['home_team'])}"
                    f" ({conf:.1f}%)" if conf is not None else ""
                )
            parts.append("")

    parts += [
        "---",
        "",
        "| Field | Value |",
        "|:---|:---|",
        f"| Season | {year} |",
        f"| Week previewed | {target if target is not None else 'n/a'} |",
        f"| Games | {len(week_games)} |",
        "| Source | `{}` |".format(os.path.relpath(pending_path, BASE_DIR) if pending_path else "n/a"),
        f"| Generated | {generated_stamp()} |",
        "",
        "Regenerate with:",
        "",
        "```bash",
        f"python predict_upcoming_matchups.py --year {year} --all-pending",
        "python generate_markdown_reports.py",
        "```",
        "",
    ]

    with open(UPCOMING_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(parts))
    return target


def update_readme(year: int, rows: List[Dict], label: str, gate: Dict) -> bool:
    if not os.path.exists(README_MD):
        return False
    with open(README_MD, encoding="utf-8") as f:
        readme = f.read()
    if README_TOP25_START not in readme or README_TOP25_END not in readme:
        return False

    block = "\n".join(
        [
            README_TOP25_START,
            "",
            f"**{year} SPI Top 25 — {release_title(label, year)}**  ",
            f"_Updated {generated_stamp()} • [Full rankings](RANKINGS.md) • "
            f"[Season predictions](PREDICTIONS.md)_",
            "",
            (f"> Preseason board — only {gate['pct']:.0f}% of teams have played, below the "
             f"{gate['threshold']:.0f}% threshold for an in-season ranking.\n"
             if gate.get("gated") else ""),
            render_top25_table(rows),
            "",
            README_TOP25_END,
        ]
    )
    start = readme.index(README_TOP25_START)
    end = readme.index(README_TOP25_END) + len(README_TOP25_END)
    with open(README_MD, "w", encoding="utf-8") as f:
        f.write(readme[:start] + block + readme[end:])
    return True


# ----------------------------------------------------------------------------
# Playoff picture — projected 12-team CFP field
# ----------------------------------------------------------------------------

# The FBS leagues outside the Power Four. The highest-ranked projected champion
# among these earns the fifth conference-champion automatic bid.
GROUP_OF_SIX = [
    "american athletic",
    "conference usa",
    "mid-american",
    "mountain west",
    "pac-12",
    "sun belt",
]


def _is_championship_note(note: str) -> bool:
    return note.strip().lower().endswith("championship")


def project_conference_champions(
    rows: List[Dict],
    standings: Dict[str, Dict],
    pending: Optional[List[Dict]] = None,
    season: Optional[List[Dict]] = None,
) -> Dict[str, Dict]:
    """Determine each conference's champion, newest evidence first.

    Precedence, per conference:
      1. ``"result"`` — the title game has been played: the actual winner of the
         conference championship game (from the season-games export).
      2. ``"schedule"`` — the title game is set but unplayed: the scheduled
         matchup (from the pending-games export), with the higher-ranked (SPI)
         team projected to win.
      3. ``"standings"`` — no title game yet: the conference's top two teams in
         the standings, higher SPI projected to win.

    A game's conference is resolved from the participants' own standings entry,
    so sponsor names in the note (e.g. "Edward Jones Big 12 Championship") don't
    matter. Singleton 'conferences' (FBS independents such as Notre Dame) have no
    title game and are skipped.
    """
    rank_of = {r["team"]: r["rank"] for r in rows}

    def higher(a: str, b: str) -> str:
        return a if rank_of.get(a, 9999) <= rank_of.get(b, 9999) else b

    def conf_of(home: str, away: str) -> Optional[str]:
        return (
            standings.get(home, {}).get("conference")
            or standings.get(away, {}).get("conference")
        )

    champions: Dict[str, Dict] = {}

    # 1) Actual results: a conference championship game that has been played.
    for g in season or []:
        if g.get("status") != "final" or not _is_championship_note(g.get("notes", "")):
            continue
        home, away = g.get("home_team", ""), g.get("away_team", "")
        conf = conf_of(home, away)
        if not conf or home not in rank_of or away not in rank_of:
            continue
        hp, ap = g.get("home_points"), g.get("away_points")
        if hp is None or ap is None:
            continue
        champ = home if hp >= ap else away
        runner = away if champ == home else home
        champions[conf] = {"champ": champ, "runner_up": runner, "source": "result"}

    # 2) Scheduled-but-unplayed title games.
    for g in pending or []:
        if not _is_championship_note(g.get("notes", "")):
            continue
        home, away = g.get("home_team", ""), g.get("away_team", "")
        conf = conf_of(home, away)
        if not conf or conf in champions or home not in rank_of or away not in rank_of:
            continue
        champ = higher(home, away)
        runner = away if champ == home else home
        champions[conf] = {"champ": champ, "runner_up": runner, "source": "schedule"}

    # 3) Fall back to the standings' top two where no title game exists yet.
    by_conf: Dict[str, List[str]] = {}
    for team, info in standings.items():
        by_conf.setdefault(info["conference"], []).append(team)
    for conf, teams in by_conf.items():
        if conf in champions or len(teams) < 2:
            continue
        ordered = sorted(teams, key=lambda t: -standings[t]["standing_index"])
        s1, s2 = ordered[0], ordered[1]
        champ = higher(s1, s2)
        runner = s2 if champ == s1 else s1
        champions[conf] = {"champ": champ, "runner_up": runner, "source": "standings"}
    return champions


def build_playoff_field(rows: List[Dict], champions: Dict[str, Dict]) -> Dict:
    """Assemble the projected 12-team field and seeding.

    - Each Power-Four champion gets an automatic bid.
    - The highest-ranked Group-of-Six champion gets the fifth auto-bid.
    - Notre Dame gets an auto-bid whenever it sits in the top 12.
    - Remaining slots go to the highest-ranked teams left (at-large).
    - All twelve are seeded straight by SPI ranking; seeds 1-4 get a bye. A
      champion ranked outside the natural top 12 (typically the G6 champ) is
      still guaranteed in and takes the lowest available seed.
    """
    rank_of = {r["team"]: r["rank"] for r in rows}
    champ_by_conf = {c: d["champ"] for c, d in champions.items()}

    p4_champs = [champ_by_conf[c] for c in POWER_CONFERENCES if c in champ_by_conf]
    g6_entries = sorted(
        (champ_by_conf[c] for c in GROUP_OF_SIX if c in champ_by_conf),
        key=lambda t: rank_of.get(t, 9999),
    )
    top_g6 = g6_entries[0] if g6_entries else None

    autobids: List[str] = []
    for t in p4_champs + ([top_g6] if top_g6 else []):
        if t not in autobids:
            autobids.append(t)

    nd_in = rank_of.get("Notre Dame", 9999) <= 12
    guaranteed = list(autobids)
    if nd_in and "Notre Dame" not in guaranteed:
        guaranteed.append("Notre Dame")

    ordered_teams = [r["team"] for r in sorted(rows, key=lambda r: r["rank"])]
    field = list(guaranteed)
    for team in ordered_teams:
        if len(field) >= 12:
            break
        if team not in field:
            field.append(team)
    field = field[:12]

    seeded = sorted(field, key=lambda t: rank_of.get(t, 9999))
    seeds = {i + 1: t for i, t in enumerate(seeded)}
    in_field = set(seeded)
    first_out = [t for t in ordered_teams if t not in in_field][:5]

    # Which conference each in-field champion won (for bid labels).
    won_conf = {}
    for conf, team in champ_by_conf.items():
        won_conf.setdefault(team, conf)

    p4_set = set(p4_champs)
    bid_type: Dict[str, str] = {}
    for t in seeded:
        if t in p4_set:
            bid_type[t] = f"{conference_label(won_conf.get(t, ''))} champ"
        elif top_g6 and t == top_g6:
            bid_type[t] = f"{conference_label(won_conf.get(t, ''))} champ · G6 auto"
        elif t == "Notre Dame" and nd_in:
            bid_type[t] = "at-large (indep. top-12 auto)"
        else:
            bid_type[t] = "at-large"

    return {
        "seeds": seeds,
        "bid_type": bid_type,
        "autobids": autobids,
        "top_g6": top_g6,
        "nd_in": nd_in,
        "first_out": first_out,
        "champ_by_conf": champ_by_conf,
    }


def render_playoff_bracket(seeds: Dict[int, str]) -> str:
    """A text bracket laid out exactly like the 12-team CFP: seeds 1-4 on byes
    into the quarterfinals, seeds 5-12 in the first round at the higher seed's
    home. QF1(1 vs 8/9)+QF4(4 vs 5/12) feed SF1; QF2(2 vs 7/10)+QF3(3 vs 6/11)
    feed SF2."""

    def tag(n: int) -> str:
        return f"({n}) {seeds.get(n, 'TBD')}"

    lines = [
        "```text",
        "        QUARTERFINALS                 SEMIFINALS            FINAL",
        "",
        f"  {tag(1):<20}─────────┐",
        "                                ├── SF1 ──┐",
        f"  {tag(4):<20}─────────┘          │",
        "                                           ├── CFP TITLE",
        f"  {tag(2):<20}─────────┐          │",
        "                                ├── SF2 ──┘",
        f"  {tag(3):<20}─────────┘",
        "",
        "  FIRST ROUND (higher seed hosts)   →   winner advances to face",
        f"    ({8}) {seeds.get(8,'TBD'):<16} vs ({9}) {seeds.get(9,'TBD'):<16} →  (1) {seeds.get(1,'TBD')}",
        f"    ({5}) {seeds.get(5,'TBD'):<16} vs ({12}) {seeds.get(12,'TBD'):<15} →  (4) {seeds.get(4,'TBD')}",
        f"    ({7}) {seeds.get(7,'TBD'):<16} vs ({10}) {seeds.get(10,'TBD'):<15} →  (2) {seeds.get(2,'TBD')}",
        f"    ({6}) {seeds.get(6,'TBD'):<16} vs ({11}) {seeds.get(11,'TBD'):<15} →  (3) {seeds.get(3,'TBD')}",
        "```",
    ]
    return "\n".join(lines)


def write_playoff_picture_md(
    year: int,
    rows: List[Dict],
    label: str,
    standings: Dict[str, Dict],
    pending: Optional[List[Dict]] = None,
    season: Optional[List[Dict]] = None,
) -> Optional[str]:
    """Write PLAYOFF_PICTURE.md: the 12-team CFP field + bracket by SPI."""
    if not standings:
        return None

    rank_of = {r["team"]: r["rank"] for r in rows}
    rec_of = {r["team"]: f"{r['wins']}-{r['losses']}" for r in rows}
    spi_of = {r["team"]: r["spi"] for r in rows}

    champions = project_conference_champions(rows, standings, pending, season)
    field = build_playoff_field(rows, champions)
    seeds = field["seeds"]
    bid_type = field["bid_type"]

    # Mode: once every Power-Four and Group-of-Six title game is decided, the
    # field is no longer a projection — the champions are settled and only the
    # seeding/at-large selection is "ours". A partial Saturday (some games still
    # to play) stays in projection mode.
    relevant_sources = [
        d["source"]
        for c, d in champions.items()
        if c in POWER_CONFERENCES or c in GROUP_OF_SIX
    ]
    champs_final = bool(relevant_sources) and all(s == "result" for s in relevant_sources)
    field_word = "Field" if champs_final else "Projected Field"
    title_suffix = "The CFP by Our Rankings" if champs_final else "Projected Bracket"

    bye_names = " · ".join(f"**({n}) {seeds[n]}**" for n in (1, 2, 3, 4) if n in seeds)

    if champs_final:
        intro = (
            "The 12-team College Football Playoff field **as the SPI rankings would"
            " set it**. The conference championships have been decided, so the"
            " champions here are final; the at-large bids and all seeding then follow"
            " this model's board. In other words: the bracket the Playoff would"
            " produce if it seeded strictly by these rankings — not the official"
            " Selection Committee bracket, which may differ."
        )
    else:
        intro = (
            "Projected 12-team College Football Playoff field, built straight off the"
            " current SPI rankings. This is a *projection from the model*, not an"
            " official CFP Selection Committee bracket."
        )

    parts = [
        f"# {year} College Football Playoff — {title_suffix} ({release_title(label, year)})",
        "",
        f"> Auto-generated {generated_stamp()} from the current SPI board "
        f"(`{os.path.basename(latest_rankings_file(year) or '')}`).",
        "> Do not edit by hand — run `python generate_markdown_reports.py` instead.",
        "",
        intro,
        "",
        f"[Rankings →](RANKINGS.md) &nbsp;•&nbsp; [This week's games →](UPCOMING.md)"
        f" &nbsp;•&nbsp; [Back to README →](README.md)",
        "",
        f"## {field_word}",
        "",
        f"**First-round byes:** {bye_names}",
        "",
        "| Seed | Team | SPI Rk | Record | SPI | How they're in |",
        "|---:|:---|---:|:---:|---:|:---|",
    ]
    for n in range(1, 13):
        if n not in seeds:
            continue
        t = seeds[n]
        bye = " 🅱️" if n <= 4 else ""
        parts.append(
            "| {seed}{bye} | {team} | {rk} | {rec} | {spi:.2f} | {bid} |".format(
                seed=n,
                bye=bye,
                team=md_escape(t),
                rk=rank_of.get(t, "—"),
                rec=rec_of.get(t, "—"),
                spi=spi_of.get(t, 0.0),
                bid=bid_type.get(t, "at-large"),
            )
        )
    parts.append("")
    parts.append("🅱️ = first-round bye (top 4 seeds)")
    parts += [
        "",
        "## Bracket",
        "",
        "Seeds 1-4 are byed into the quarterfinals. Seeds 5-12 meet in the first"
        " round at the higher seed's home site.",
        "",
        render_playoff_bracket(seeds),
    ]

    # Conference champions
    SOURCE_TAG = {"result": "✅ final", "schedule": "set", "standings": "proj."}
    GAME_VERB = {"result": "def.", "schedule": "over", "standings": "over"}
    champ_heading = "Conference Champions" if champs_final else "Projected Conference Champions"
    if champs_final:
        champ_blurb = (
            "Champions decided on the field (✅). Any conference still showing"
            " *set*/*proj.* has a title game that is scheduled or not yet set,"
            " with the higher-ranked (SPI) team projected to win."
        )
        champ_col, game_col = "Champion", "Title Game (winner first)"
    else:
        champ_blurb = (
            "Title games that are set use the actual scheduled matchup; the"
            " higher-ranked (SPI) team is projected to win. Where a title game is"
            " not yet set, the conference's top two in the standings are used."
        )
        champ_col, game_col = "Projected Champion", "Title Game (projected winner first)"
    parts += [
        "",
        f"## {champ_heading}",
        "",
        champ_blurb,
        "",
        f"| Conference | {champ_col} | {game_col} | Status |",
        "|:---|:---|:---|:---:|",
    ]
    # Order: P4 first (by champ rank), then G6 (by champ rank).
    def conf_sort(item):
        conf, d = item
        return (conf not in POWER_CONFERENCES, rank_of.get(d["champ"], 9999))

    for conf, d in sorted(champions.items(), key=conf_sort):
        champ, runner = d["champ"], d["runner_up"]
        src = d.get("source", "standings")
        parts.append(
            "| {conf} | {champ} (#{crk}) | #{crk} {champ} {verb} #{rrk} {runner} | {flag} |".format(
                conf=md_escape(conference_label(conf)),
                champ=md_escape(champ),
                crk=rank_of.get(champ, "—"),
                runner=md_escape(runner),
                rrk=rank_of.get(runner, "—"),
                verb=GAME_VERB.get(src, "over"),
                flag=SOURCE_TAG.get(src, "proj."),
            )
        )

    # Auto-bid summary + bubble
    top_g6 = field["top_g6"]
    p4_bits = [
        f"{seeds_team} ({conference_label(c)})"
        for c in POWER_CONFERENCES
        if (seeds_team := field["champ_by_conf"].get(c))
    ]
    first_out = field["first_out"]
    parts += [
        "",
        "## Automatic Bids",
        "",
        f"- **Power Four champions:** {', '.join(p4_bits) if p4_bits else '—'}",
        (
            f"- **Group of Six auto-bid:** {top_g6} (#{rank_of.get(top_g6, '—')}) —"
            f" the highest-ranked {'' if champs_final else 'projected '}Group-of-Six champion."
            if top_g6
            else "- **Group of Six auto-bid:** —"
        ),
        (
            f"- **Notre Dame:** in at #{rank_of.get('Notre Dame', '—')} — an independent,"
            " awarded an auto-bid whenever it lands in the top 12."
            if field["nd_in"]
            else "- **Notre Dame:** not in the top 12, so no independent auto-bid."
        ),
        "",
        "## First Four Out",
        "",
        (
            " · ".join(f"{t} (#{rank_of.get(t, '—')})" for t in first_out)
            if first_out
            else "—"
        ),
        "",
        "## How this bracket is built" if champs_final else "## How this projection works",
        "",
        (
            "1. **Conference champions.** The actual champions — the teams that won"
            " their conference title games."
            if champs_final
            else "1. **Conference champions.** Once a title game is set, the actual"
            " scheduled matchup is used and the higher-ranked (SPI) team is projected"
            " to win. Before it is set, the conference's top two in the standings are"
            " used instead."
        ),
        "2. **Automatic bids (5).** The four Power-Four champions, plus the"
        " highest-ranked Group-of-Six champion.",
        "3. **Notre Dame.** As an independent it has no conference to win, but it"
        " takes a bid whenever it is ranked in the top 12.",
        "4. **At-large.** The remaining spots go to the highest-ranked teams left.",
        "5. **Seeding.** All twelve are seeded straight by SPI ranking (no special"
        " seeding for champions), and the top four seeds receive a first-round bye."
        " A champion ranked outside the top 12 is still guaranteed in and takes the"
        " lowest seed, bumping the last at-large.",
        "",
    ]

    content = "\n".join(parts).rstrip() + "\n"
    with open(PLAYOFF_MD, "w", encoding="utf-8") as fh:
        fh.write(content)
    return PLAYOFF_MD


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", type=int, default=dt.date.today().year)
    parser.add_argument(
        "--rankings-file",
        type=str,
        default="",
        help="Explicit rankings CSV to publish (bypasses the in-season gate).",
    )
    parser.add_argument(
        "--min-played-pct",
        type=float,
        default=DEFAULT_MIN_PLAYED_PCT,
        help=(
            "Share of teams that must have played before an in-season board is published "
            f"instead of the preseason one (default: {DEFAULT_MIN_PLAYED_PCT:.0f})."
        ),
    )
    args = parser.parse_args()

    if args.rankings_file:
        rankings_path = args.rankings_file
        if not os.path.isabs(rankings_path):
            rankings_path = os.path.join(BASE_DIR, rankings_path)
        label = snapshot_label(rankings_path)
        gate = {"gated": False, "pct": None, "threshold": args.min_played_pct}
    else:
        rankings_path, label, gate = resolve_rankings_source(args.year, args.min_played_pct)

    rows = rankings_rows(rankings_path)
    if not rows:
        raise SystemExit(f"No ranking rows parsed from {rankings_path}")

    schedules, sources = build_team_schedules(args.year)

    write_rankings_md(args.year, rankings_path, rows, label, gate)
    write_predictions_md(args.year, rows, schedules, sources, label)
    pending, pending_path = load_pending_games(args.year)
    upcoming_target = write_upcoming_md(args.year, rows, pending, pending_path)
    season_games, _ = load_season_games(args.year)
    playoff_target = write_playoff_picture_md(
        args.year, rows, label, load_team_standings(label), pending, season_games
    )
    readme_updated = update_readme(args.year, rows, label, gate)

    print(f"Season:           {args.year} ({release_title(label, args.year)})")
    print(f"Rankings source:  {os.path.relpath(rankings_path, BASE_DIR)}")
    if gate.get("gated"):
        print(
            f"In-season gate:   HELD BACK — {gate['pct']:.0f}% of teams played "
            f"(need {gate['threshold']:.0f}%); using preseason instead of {gate['held_back_file']}"
        )
    elif gate.get("pct") is not None:
        print(f"In-season gate:   passed — {gate['pct']:.0f}% of teams have played")
    print(f"Teams ranked:     {len(rows)}")
    print(f"Teams scheduled:  {sum(1 for r in rows if schedules.get(r['team']))}")
    print(f"Wrote:            {os.path.relpath(RANKINGS_MD, BASE_DIR)}")
    print(f"Wrote:            {os.path.relpath(PREDICTIONS_MD, BASE_DIR)}")
    print(f"Wrote:            {os.path.relpath(UPCOMING_MD, BASE_DIR)} "
          f"(week {upcoming_target if upcoming_target is not None else 'n/a'})")
    if playoff_target:
        print(f"Wrote:            {os.path.relpath(PLAYOFF_MD, BASE_DIR)}")
    else:
        print("Playoff picture:  skipped — no team_standings export for this release")
    print(f"README Top 25:    {'updated' if readme_updated else 'markers not found — skipped'}")


if __name__ == "__main__":
    main()
