"""Command line interface."""

from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from typing import Optional

import typer
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn
from rich.live import Live
from rich.table import Table
from rich.text import Text

from . import ui
from .changes import find_movers, load_snapshot, save_snapshot
from .league import LeagueSettings
from .lineup import find_swaps
from .fantasypros import load_weekly_consensus
from .projections import load_week_points
from .recommend import recommend
from .season import build_season_session
from .session import build_session, load_config, save_config
from .simulate import RolloutConfig
from .sleeper import SleeperClient, SleeperError, clear_cache
from .standings import flat as flat_weeks, league_leverage
from .waivers import (
    SIMS,
    TIMING_SLACK,
    WORTH_DOING,
    bench_locked,
    carried_availability,
    carried_teams,
    LONG_TERM,
    droppable_ids,
    forced_drops,
    ir_moves,
    ir_stuck,
    load_horizon,
    locked_teams,
    open_roster_spots,
    plan_moves,
    remaining_weeks,
    roster_overflow,
    shortlist_free_agents,
    simulate,
    stream_floors,
)

app = typer.Typer(add_completion=False, help="Draft assistant for Sleeper leagues.")
console = Console()


@app.callback()
def main(
    clear: bool = typer.Option(
        False, "--clear-cache", help="Delete cached Sleeper and FantasyPros data before running."
    ),
) -> None:
    if clear:
        console.print(f"[dim]cleared {clear_cache()} cached responses[/dim]")


def _opts(
    username: Optional[str],
    league_id: Optional[str],
    draft_id: Optional[str],
    season: Optional[str],
    slot: Optional[int],
    overrides: Optional[str] = None,
) -> dict:
    cfg = load_config()
    return {
        "username": username or cfg.get("username"),
        "user_id": cfg.get("user_id"),
        "league_id": league_id or cfg.get("league_id"),
        "draft_id": draft_id or cfg.get("draft_id"),
        "season": season or cfg.get("season"),
        "slot": slot or cfg.get("slot"),
        "overrides": overrides or cfg.get("overrides"),
    }


def _no_user(username: str) -> str:
    if "@" in username:
        return (
            f"{username!r} is an email address. Sleeper's API only accepts your public "
            "username handle - find it in the Sleeper app under Account, or in the URL "
            "of your league page."
        )
    return f"no Sleeper user named {username!r}"


U = typer.Option(None, "--username", "-u", help="Your Sleeper username.")
L = typer.Option(None, "--league-id", "-l", help="Sleeper league id.")
D = typer.Option(None, "--draft-id", "-d", help="Sleeper draft id (works for mocks too).")
S = typer.Option(None, "--season", help="Season, e.g. 2026.")
SL = typer.Option(None, "--slot", help="Your draft slot, if it cannot be detected.")
OV = typer.Option(None, "--projections", help="CSV of your own projections/ADP to overlay.")
SIM = typer.Option(300, "--sims", help="Draft simulations per candidate. More is steadier, slower.")
RISK = typer.Option(
    None, "--risk",
    help="Percentile of your simulated seasons to optimise: 0.25 protects the floor, "
         "0.75 chases upside. Default optimises the average.",
)
NOFP = typer.Option(False, "--no-consensus", help="Skip FantasyPros expert consensus.")
STRAT = typer.Option(
    "lineup", "--strategy",
    help="How to rank. 'lineup' scores what a player adds to your starting lineup and "
         "backtests best. 'vona' also subtracts what his position would still offer at "
         "your next pick. 'simulate' plays the rest of the draft out - backtests worst, "
         "kept for comparison and required by --objective win.",
)
OBJ = typer.Option(
    "points", "--objective",
    help="'points' maximises your expected total. 'win' maximises the chance of "
         "finishing top of the league, which is where a player's upside actually pays.",
)
RID = typer.Option(None, "--roster-id", help="Your roster id, if it cannot be detected.")
WK = typer.Option(None, "--week", help="Week to plan for. Default is Sleeper's current week.")


@app.command()
def setup(
    username: Optional[str] = U,
    league_id: Optional[str] = L,
    slot: Optional[int] = SL,
    season: Optional[str] = S,
) -> None:
    """Save your league so other commands need no flags.

    Give a username, or a league id straight from your Sleeper league URL.
    With only a league id, add --slot so the app knows which team is yours.
    """
    if not username and not league_id:
        raise typer.BadParameter("give --username or --league-id")
    with SleeperClient() as client:
        season = season or str(client.state().get("season"))
        if not username:
            league = client.league(league_id)
            if not league:
                raise typer.BadParameter(f"no Sleeper league with id {league_id!r}")
            cfg = load_config()
            cfg.update(league_id=str(league_id), season=str(league.get("season") or season))
            if slot:
                cfg["slot"] = int(slot)
            save_config(cfg)
            console.print(f"[green]Saved.[/] {league.get('name')} ({cfg['season']})")
            if not slot:
                console.print("[yellow]No draft slot set — pass --slot to see your own roster.[/]")
            raise typer.Exit(0)
        user = client.user(username)
        if not user:
            raise typer.BadParameter(_no_user(username))
        leagues = client.user_leagues(str(user["user_id"]), season)
        if not league_id:
            if not leagues:
                console.print(f"[yellow]{username} has no {season} leagues.[/]")
                raise typer.Exit(1)
            if len(leagues) == 1:
                league_id = str(leagues[0]["league_id"])
            else:
                _print_leagues(leagues)
                console.print("\nRe-run with [bold]--league-id[/] to choose one.")
                raise typer.Exit(0)
        cfg = load_config()
        cfg.update(
            username=username,
            user_id=str(user["user_id"]),
            league_id=str(league_id),
            season=season,
        )
        if slot:
            cfg["slot"] = int(slot)
        save_config(cfg)
        name = next(
            (l.get("name") for l in leagues if str(l["league_id"]) == str(league_id)), league_id
        )
        console.print(f"[green]Saved.[/] {username} → {name} ({season})")


def _print_leagues(leagues: list[dict]) -> None:
    table = Table("League", "ID", "Teams", "Status")
    for lg in leagues:
        table.add_row(
            lg.get("name", "?"),
            str(lg.get("league_id")),
            str(lg.get("total_rosters")),
            str(lg.get("status")),
        )
    console.print(table)


@app.command()
def leagues(username: Optional[str] = U, season: Optional[str] = S) -> None:
    """List your Sleeper leagues for a season."""
    cfg = load_config()
    username = username or cfg.get("username")
    if not username:
        raise typer.BadParameter("pass --username or run `sleeper-fantasy-nfl-engine setup` first")
    with SleeperClient() as client:
        user = client.user(username)
        if not user:
            raise typer.BadParameter(_no_user(username))
        season = season or cfg.get("season") or str(client.state().get("season"))
        _print_leagues(client.user_leagues(str(user["user_id"]), season))


@app.command()
def board(
    username: Optional[str] = U,
    league_id: Optional[str] = L,
    draft_id: Optional[str] = D,
    season: Optional[str] = S,
    slot: Optional[int] = SL,
    projections: Optional[str] = OV,
    sims: int = SIM,
    risk: Optional[float] = RISK,
    no_consensus: bool = NOFP,
    strategy: str = STRAT,
    objective: str = OBJ,
    limit: int = typer.Option(12, "--limit", "-n", help="How many picks to show."),
) -> None:
    """Rank the board for your next pick."""
    with SleeperClient() as client:
        session = _session(client, username, league_id, draft_id, season, slot,
                           projections, not no_consensus)
        console.print(_screen(session, limit, sims, risk, objective, strategy))


@app.command()
def compare(
    username: Optional[str] = U,
    league_id: Optional[str] = L,
    draft_id: Optional[str] = D,
    season: Optional[str] = S,
    slot: Optional[int] = SL,
    projections: Optional[str] = OV,
    sims: int = SIM,
    no_consensus: bool = NOFP,
    limit: int = typer.Option(8, "--limit", "-n", help="How many picks to show per strategy."),
) -> None:
    """Rank the board under every strategy side by side, for a second opinion.

    lineup backtests clearly best over 2024-25 (see README) and is what board
    and watch act on. This is for checking whether the strategies agree at the
    moment of your actual pick, not for picking a different default.
    """
    with SleeperClient() as client:
        session = _session(client, username, league_id, draft_id, season, slot,
                           projections, not no_consensus)
        picks = session.my_picks(limit=8)
        results = {}
        for strat in ("lineup", "vona", "simulate"):
            results[strat] = recommend(
                session.league, session.state, session.players, session.replacement,
                session.my_roster_id, picks, limit=limit,
                cfg=RolloutConfig(sims=sims, strategy=strat),
            )
        table, strategies = ui.compare_table(results, limit)
        on_clock = session.on_clock()
        my_next = picks[0] if picks else None
        console.print(ui.header(session.league, session.state, my_next, on_clock))
        console.print()
        console.print(ui.compare_verdict(results))
        console.print()
        console.print(table)
        console.print(
            Text(
                "Each column shows rank and points behind that strategy's own top pick. "
                "Simulate is noisier than the other two; raise --sims if it looks unstable.",
                style="dim",
            )
        )


@app.command()
def watch(
    username: Optional[str] = U,
    league_id: Optional[str] = L,
    draft_id: Optional[str] = D,
    season: Optional[str] = S,
    slot: Optional[int] = SL,
    projections: Optional[str] = OV,
    sims: int = SIM,
    risk: Optional[float] = RISK,
    no_consensus: bool = NOFP,
    strategy: str = STRAT,
    objective: str = OBJ,
    interval: float = typer.Option(10.0, "--interval", "-i", help="Seconds between polls."),
    limit: int = typer.Option(12, "--limit", "-n", help="How many picks to show."),
) -> None:
    """Follow the draft live and re-rank after every pick.

    Every pick is ranked under all three strategies, so a disagreement shows up
    while there is still time to think about it. The closed-form two rank in
    milliseconds and paint at once; simulate takes seconds, so it runs on a
    worker thread and its column fills in behind, marked until it lands.

    The line under the header says when the board was last read, whether it came
    straight from Sleeper, and how current the simulate column is.
    """
    primary, fast = _watch_strategies(strategy, objective)

    with SleeperClient() as client:
        session = _session(client, username, league_id, draft_id, season, slot,
                           projections, not no_consensus)
        poll: dict = {"error": None}
        results: dict = {}
        sim: dict = {"future": None, "at": None, "ranked_at": None,
                     "started": None, "error": None}
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="simulate")

        def start_simulate() -> None:
            """Hand simulate a frozen copy of the board and let it run behind."""
            if sim["future"] is not None:
                # Only bites if it has not started; stops picks arriving faster
                # than a rollout from queueing a backlog of dead work.
                sim["future"].cancel()
            snapshot = replace(session.state, picks=list(session.state.picks))
            sim["at"] = len(snapshot.picks)
            sim["started"] = time.time()
            sim["future"] = pool.submit(
                _rank, session, snapshot, session.my_roster_id, "simulate",
                limit, sims, risk, objective,
            )

        def collect(block: bool = False) -> None:
            future: Future | None = sim["future"]
            if future is None or not (block or future.done()):
                return
            sim["future"] = None
            sim["started"] = None
            try:
                results["simulate"] = future.result()
                sim["ranked_at"] = sim["at"]
                sim["error"] = None
            except Exception as exc:  # a failed rollout must not kill the watch
                sim["error"] = str(exc)

        def rank_board() -> None:
            """Paint from the closed-form strategies; simulate catches up after."""
            for strat in fast:
                results[strat] = _rank(session, session.state, session.my_roster_id,
                                       strat, limit, sims, risk, objective)
            start_simulate()
            if primary == "simulate":
                # Nothing to draw without it, so this one wait is unavoidable.
                collect(block=True)

        def render() -> object:
            return _watch_screen(session, results, primary, limit, interval,
                                 poll["error"], sim)

        rank_board()
        last = len(session.state.picks)
        polled = time.time()
        try:
            with Live(render(), console=console, screen=True, refresh_per_second=4) as live:
                while True:
                    if time.time() - polled >= interval:
                        polled = time.time()
                        try:
                            session.refresh_picks()
                            poll["error"] = None
                        except SleeperError as exc:
                            # Keep the last good board; the status line says why.
                            poll["error"] = str(exc)
                        else:
                            if len(session.state.picks) != last:
                                last = len(session.state.picks)
                                rank_board()
                    collect()
                    live.update(render())
                    if session.state.status == "complete" and sim["future"] is None:
                        break
                    # Tick faster than the poll so the clocks in the status line
                    # stay honest while simulate is still running.
                    time.sleep(1.0)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        console.print("[green]Draft complete.[/]")


@app.command()
def roster(
    username: Optional[str] = U,
    league_id: Optional[str] = L,
    draft_id: Optional[str] = D,
    season: Optional[str] = S,
    slot: Optional[int] = SL,
    projections: Optional[str] = OV,
    no_consensus: bool = NOFP,
) -> None:
    """Show your drafted roster and which starter slots are still open."""
    with SleeperClient() as client:
        session = _session(client, username, league_id, draft_id, season, slot,
                           projections, not no_consensus)
        console.print(ui.roster_panel(session.league, session.my_players()))


@app.command()
def available(
    position: Optional[str] = typer.Option(None, "--pos", "-p", help="Filter by position."),
    username: Optional[str] = U,
    league_id: Optional[str] = L,
    draft_id: Optional[str] = D,
    season: Optional[str] = S,
    slot: Optional[int] = SL,
    projections: Optional[str] = OV,
    no_consensus: bool = NOFP,
    limit: int = typer.Option(25, "--limit", "-n", help="How many players to list."),
) -> None:
    """List the best players still on the board, by raw value."""
    with SleeperClient() as client:
        session = _session(client, username, league_id, draft_id, season, slot,
                           projections, not no_consensus)
        pool = session.available()
        if position:
            pool = [p for p in pool if p.position == position.upper()]
        pool.sort(key=lambda p: -p.vorp)
        table = Table("Player", "Pos", "Tm", "Proj", "VOR", "Floor", "Ceil", "ADP", "Bye",
                      title="On the board")
        for p in pool[:limit]:
            table.add_row(
                p.label,
                f"{p.position}{p.pos_rank}",
                p.team or "FA",
                f"{p.points:.0f}",
                f"{p.vorp:+.0f}",
                f"{p.floor:.0f}",
                f"{p.ceiling:.0f}",
                "—" if p.adp >= 999 else f"{p.adp:.0f}",
                str(p.bye or "—"),
            )
        console.print(table)


@app.command()
def lineup(
    username: Optional[str] = U,
    league_id: Optional[str] = L,
    season: Optional[str] = S,
    roster_id: Optional[int] = RID,
    week: Optional[int] = WK,
    projections: Optional[str] = OV,
    no_consensus: bool = NOFP,
) -> None:
    """Compare your saved lineup to the optimal one for a week."""
    with SleeperClient() as client:
        sess = _season_session(client, username, league_id, season, roster_id,
                               projections, not no_consensus)
        row = sess.my_roster()
        if row is None:
            console.print("[yellow]Could not tell which team is yours — pass --roster-id.[/]")
            raise typer.Exit(1)
        current = _planning_week(client)
        wk = week or current

        # The experts rank the upcoming week only. Asked for a later one, this
        # falls back to Sleeper alone rather than dressing last week's opinion
        # up as this week's.
        rows: list = []
        if not no_consensus and wk == current:
            try:
                rows = load_weekly_consensus(sess.league.scoring_format, client.cache_dir)
            except Exception:
                pass

        rostered_ids = {str(pid) for pid in (row.get("players") or [])}
        # Before a team's final injury report its players' tags are last week's.
        stale: set[str] = set()
        if wk == current:
            try:
                stale = carried_teams(client, sess.season, wk)
            except SleeperError:
                stale = set()
        week_points = {
            p.player_id: p
            for p in load_week_points(client, sess.league, sess.season, wk, consensus=rows,
                                      carried_teams=stale,
                                      carried_discount=carried_availability)
        }
        roster = [week_points[pid] for pid in rostered_ids if pid in week_points]
        # Anyone the weekly feed has nothing for (a bye, an untracked backup)
        # cannot be recommended blind, so he is seated at zero rather than left
        # out - leaving him out would let the optimiser ignore that he holds a
        # slot at all.
        for pid in rostered_ids - set(week_points):
            base = sess.players.get(pid)
            if base is not None:
                roster.append(replace(base, points=0.0))

        if not rows:
            console.print(
                "[yellow]No expert consensus for this week — Sleeper projections only.[/]"
            )
        # A player whose game has kicked off cannot be moved in either direction.
        locked: set[str] = set()
        if wk == current:
            try:
                kicked_off = locked_teams(client, sess.season, wk)
            except SleeperError:
                kicked_off = set()
            locked = {p.player_id for p in roster if p.team in kicked_off}
        tagged = sorted(f"{p.name} ({p.injury_status})" for p in roster
                        if p.injury_status and p.injury_status not in LONG_TERM
                        and p.team in stale)
        if tagged:
            console.print(f"[dim]Final injury reports not out yet, so these tags are last "
                          f"week's and priced as a chance he misses again: "
                          f"{', '.join(tagged)}.[/]")
        if locked:
            names = ", ".join(sorted(p.name for p in roster if p.player_id in locked))
            console.print(f"[dim]Already played, so they stay where they are: {names}.[/]")
        swaps = find_swaps(sess.league, roster, sess.my_starter_ids(), locked=locked)
        if not swaps:
            console.print(f"[green]Your week {wk} lineup already matches the optimiser.[/]")
            raise typer.Exit(0)

        table = Table("Start", "Proj", "Rank", "Over", "Proj", "Rank", "Edge", "Call",
                      title=f"Week {wk} lineup changes")
        for s in swaps:
            table.add_row(
                ui.player_cell(s.start), f"{s.start.points:.1f}", ui.rank_cell(s.start),
                ui.player_cell(s.sit),
                f"{s.sit.points:.1f}" if s.sit else "—",
                ui.rank_cell(s.sit) if s.sit else "—",
                f"{s.edge:+.1f}",
                Text("coin flip", style="dim") if s.close_call
                else Text("clear", style="green"),
            )
        console.print(table)
        if any(s.close_call for s in swaps):
            console.print(
                "[dim]A coin flip is a swap the experts do not separate — the gap "
                "between them is smaller than how much they disagree.[/]"
            )


@app.command()
def waivers(
    position: Optional[str] = typer.Option(None, "--pos", "-p", help="Only consider one position."),
    username: Optional[str] = U,
    league_id: Optional[str] = L,
    season: Optional[str] = S,
    roster_id: Optional[int] = RID,
    weeks: Optional[int] = typer.Option(
        None, "--weeks",
        help="How many weeks ahead to value. Default is the rest of the season.",
    ),
    sims: int = typer.Option(
        SIMS, "--sims",
        help="Simulated seasons behind every value. 0 takes projections at face value.",
    ),
    projections: Optional[str] = OV,
    no_consensus: bool = NOFP,
    limit: int = typer.Option(8, "--limit", "-n", help="How many moves to list."),
    equal_weeks: bool = typer.Option(
        False, "--equal-weeks",
        help="Count a point the same in every week, instead of weighting each week "
             "by what it decides for your playoff race.",
    ),
) -> None:
    """Decide whether to sign anyone today, and who to drop to make room.

    A signing is recommended only if it raises your rest-of-season total after
    paying for the drop, and only if today is the time to make it. Values come
    from Sleeper's weekly projections blended with FantasyPros' rankings for
    this week and the rest of the season, played out over simulated seasons
    with injuries and changing roles, and weighted by what each week decides.
    """
    with SleeperClient() as client:
        sess = _season_session(client, username, league_id, season, roster_id,
                               projections, not no_consensus)
        row = sess.my_roster()
        if row is None:
            console.print("[yellow]Could not tell which team is yours — pass --roster-id.[/]")
            raise typer.Exit(1)
        current = _planning_week(client)
        horizon_weeks = remaining_weeks(current, weeks)
        if not horizon_weeks:
            console.print("[yellow]No weeks left in the season to plan for.[/]")
            raise typer.Exit(0)

        with console.status(
            f"loading weeks {horizon_weeks[0]}–{horizon_weeks[-1]} projections…"
        ):
            horizon = load_horizon(client, sess.league, sess.season, horizon_weeks,
                                   consensus=not no_consensus)
            # Built from the weekly projections, not the season ones: a
            # player who has earned a role since the season projections were
            # written has a weekly number and may have no season number.
            taken = sess.rostered_ids()
            mine = [str(pid) for pid in (row.get("players") or [])]
            roster = [horizon.players.get(pid) or sess.players.get(pid) for pid in mine]
            roster = [p for p in roster if p is not None]
            wire = [p for pid, p in horizon.players.items() if pid not in taken]
            # A free agent whose game has kicked off cannot help this week.
            try:
                locked = bench_locked(
                    horizon, wire, locked_teams(client, sess.season, horizon_weeks[0]))
            except SleeperError:
                locked = 0
            floors = stream_floors(horizon, wire)
            leverage = (
                flat_weeks(horizon_weeks) if equal_weeks
                else league_leverage(client, sess.league, sess.rosters,
                                     sess.my_roster_id, horizon)
            )
            pool = wire
            if position:
                pool = [p for p in pool if p.position == position.upper()]
            pool = shortlist_free_agents(horizon, pool)
            # Who else is after the same players: the other rosters, and the
            # players most added across Sleeper in the last day.
            rivals = [
                [horizon.players[str(pid)] for pid in (r.get("players") or [])
                 if str(pid) in horizon.players]
                for r in sess.rosters if int(r["roster_id"]) != sess.my_roster_id
            ]
            try:
                trending = {str(t.get("player_id")): i
                            for i, t in enumerate(client.trending("add"), start=1)}
            except SleeperError:
                trending = {}
        with console.status(f"simulating {sims} seasons…"):
            runs = simulate(horizon, {p.player_id for p in roster + pool}, sims)
            # A player on IR who no longer qualifies must come off it before
            # Sleeper accepts any add, so plan as if he were back on the bench.
            stuck = ir_stuck(sess.league, row, horizon.status, set(horizon.players))
            if stuck:
                row = {**row, "reserve": [pid for pid in (row.get("reserve") or [])
                                          if str(pid) not in stuck]}
            # A tag from last week's game on a player Sleeper projects to play
            # this week: he is expected back, so not parked.
            playing = {pid for pid in horizon.carried
                       if horizon.points.get(horizon_weeks[0], {}).get(pid, 0.0) > 0}
            to_ir = ir_moves(sess.league, row, horizon.status, playing)
            payable = droppable_ids(row) - set(to_ir)
            # Over the limit, the releases come first: Sleeper accepts no other
            # change until they are made. An IR move counts towards them.
            over = roster_overflow(sess.league, row) - len(to_ir)
            released = []
            if over > 0:
                released = forced_drops(sess.league, horizon, roster, over, droppable=payable,
                                        runs=runs, floors=floors, weights=leverage.weights)
                gone = {p.player_id for p, _ in released}
                roster = [p for p in roster if p.player_id not in gone]
                payable -= gone
            spare = max(0, open_roster_spots(sess.league, row) + len(to_ir)
                        - roster_overflow(sess.league, row))
            moves, steps = plan_moves(
                sess.league, horizon, roster, pool, spare_spots=spare, limit=limit,
                droppable=payable, runs=runs, floors=floors,
                weights=leverage.weights, rivals=rivals, trending=trending,
            )

        # A failed FantasyPros fetch must not pass Sleeper's numbers off as
        # the blend. The two rankings fail separately, so say which weeks.
        missing = horizon.sleeper_only
        if missing:
            weeks_text = (f"week {missing[0]}" if len(missing) == 1
                          else f"weeks {missing[0]}–{missing[-1]}")
            console.print(
                f"[yellow]No expert consensus for {weeks_text} — Sleeper projections only.[/]"
            )
        if sess.league.league_type:
            console.print(
                "[yellow]Keeper or dynasty league: these values cover this season only.[/]"
            )
        console.print(ui.week_outlook(sess.league, horizon, roster))
        console.print(ui.leverage_note(leverage))
        if released:
            names = " and ".join(f"{p.name} (costs {cost:.1f})" for p, cost in released)
            console.print(
                f"[bold red]Your roster is {len(released)} over its limit.[/] Sleeper blocks "
                f"every change, lineup included, until you release {len(released)}. "
                f"[bold]Release {names} first.[/] The moves below assume you have."
            )
        if locked:
            console.print(
                f"[dim]{locked} free agents have already played this week; "
                f"they are valued from week {horizon_weeks[0] + 1}.[/]"
            )
        for pid in stuck:
            name = horizon.players[pid].name
            fate = ("release him" if pid in {p.player_id for p, _ in released}
                    else "activate him")
            console.print(
                f"[bold red]{name} is on injured reserve without a designation that "
                f"qualifies.[/] Sleeper blocks every add until he comes off it: {fate}. "
                f"The moves below assume you have."
            )
        for pid in to_ir:
            name = horizon.players[pid].name if pid in horizon.players else pid
            console.print(
                f"[bold]Move {name} to injured reserve first.[/] It frees a roster spot, "
                f"so a signing needs no drop."
            )
        console.print()

        # FAAB leagues bid for a claim; the rest go by priority.
        cfg = sess.league.settings
        faab = int(cfg.get("waiver_type") or 0) == 2
        budget = float(cfg.get("waiver_budget") or 0) - float(
            (row.get("settings") or {}).get("waiver_budget_used") or 0)
        weeks_left = len(remaining_weeks(current))

        def claim(m) -> str:
            who = []
            if m.demand:
                who.append(f"{m.demand} team{'s' if m.demand > 1 else ''}")
            if m.trending:
                who.append(f"#{m.trending} trending")
            wanted = ", ".join(who) or "uncontested"
            if not faab:
                return wanted
            return f"${m.bid(budget, float(cfg.get('waiver_bid_min') or 0), weeks_left)} · {wanted}"

        def sentence(m) -> str:
            drop = f", drop {m.drop.label}" if m.drop else " into your open roster spot"
            return f"Sign {m.add.label}{drop}"

        span = f"weeks {horizon_weeks[0]}–{horizon_weeks[-1]}"
        if not steps:
            console.print(
                f"[green]Stand pat.[/] No signing made today adds {WORTH_DOING:.0f} points "
                f"to your {span} total."
            )
            waiting = next((m for m in moves if not m.act_now), None)
            if waiting:
                console.print(
                    f"[dim]Diarise week {waiting.sign_week}: {waiting.add.name} and others "
                    f"like him are worth about {waiting.sign_value:+.1f} then.[/]"
                )
        else:
            best = steps[0]
            cost = ""
            if best.drop:
                cost = (f" He adds {best.add_value:+.1f}; losing {best.drop.name} "
                        f"costs {best.drop_cost:.1f}.")
            console.print(
                f"[bold]{sentence(best)}.[/] Worth [green]{best.gain:+.1f}[/] "
                f"points over {span}.{cost}"
            )
            if best.experts:
                console.print(
                    f"[yellow]Check this one: the {best.experts} on rest-of-season rank "
                    f"({horizon.ranks(best.add)} against {horizon.ranks(best.drop)}).[/]"
                )
            # Two seeds can order moves this close either way. Say so, so
            # the first row is not read as a clear winner.
            close = [m for m in moves if m.act_now and m is not best
                     and best.gain - m.gain < TIMING_SLACK]
            if close:
                names = ", ".join(f"{m.add.name} ({m.gain:+.1f})" for m in close)
                console.print(
                    f"[dim]Too close to separate from: {names}. The simulation does not "
                    f"split moves under {TIMING_SLACK:.0f} point apart.[/]"
                )
            for step in steps[1:]:
                console.print(f"Then: {sentence(step)}. Worth [green]{step.gain:+.1f}[/] more.")
            if faab:
                console.print(f"[dim]${budget:.0f} of your waiver budget is left.[/]")
        if not moves:
            raise typer.Exit(0)

        def cell(player) -> Text:
            if player is None:
                return Text("(open spot)", style="dim")
            text = Text(player.label)
            text.append(f"\n{horizon.ranks(player)}", style="dim")
            return text

        console.print()
        table = Table("Sign", "Drop", "Adds", "Drop costs", "Net", "Starts", "Claim", "When",
                      title=f"{span}, {max(sims, 1)} simulated seasons")
        for m in moves:
            when = Text(m.reason(), style="" if m.act_now else "dim")
            if m.experts:
                when.append(f"\n{m.experts}", style="yellow")
            table.add_row(
                cell(m.add), cell(m.drop),
                f"{m.add_value:+.1f}",
                f"{-m.drop_cost:+.1f}" if m.drop else "—",
                f"{m.gain:+.1f}",
                f"{m.starts:.1f}",
                claim(m),
                when,
            )
        console.print(table)
        console.print(Text(
            "Each row is scored as the only move you make. Under each name: his "
            "FantasyPros rank this week and for the rest of the season. Adds: what he "
            "scores for you above what the wire would give you anyway. Drop costs: the "
            "same for the player you lose. Starts: weeks he would start, on average. "
            "Claim: " + ("a bid, and " if faab else "") + "who else is after him.",
            style="dim",
        ))
        if spare:
            console.print(
                Text(f"{spare} roster spot(s) open, so these need no drop.", style="dim")
            )


@app.command()
def alerts(
    username: Optional[str] = U,
    league_id: Optional[str] = L,
    season: Optional[str] = S,
    projections: Optional[str] = OV,
    no_consensus: bool = NOFP,
) -> None:
    """Flag players whose season projection moved a lot since the last run.

    There is no news feed behind this - it notices an injury or a depth-chart
    change the same way, indirectly, as a projection that jumped. Silent on
    the first run for a league, since there is nothing yet to compare against.
    """
    with SleeperClient() as client:
        sess = _season_session(client, username, league_id, season, None,
                               projections, not no_consensus)
        previous = load_snapshot(client.cache_dir, sess.league.league_id, sess.season)
        players = list(sess.players.values())
        movers = find_movers(players, previous)
        save_snapshot(client.cache_dir, sess.league.league_id, sess.season, players)
        if not previous:
            console.print("[dim]First run for this league — nothing to compare to yet.[/]")
            raise typer.Exit(0)
        if not movers:
            console.print("[green]No projection has moved enough to flag.[/]")
            raise typer.Exit(0)
        table = Table("Player", "Pos", "Tm", "Was", "Now", "Change", title="Projection movers")
        for m in movers:
            table.add_row(
                m.player.label,
                f"{m.player.position}{m.player.pos_rank}",
                m.player.team or "FA",
                f"{m.previous:.0f}",
                f"{m.current:.0f}",
                f"{m.delta:+.0f}",
            )
        console.print(table)


@app.command()
def backtest(
    username: Optional[str] = U,
    league_id: Optional[str] = L,
    season: str = typer.Option("2025", "--season", help="A finished season to replay."),
    reps: int = typer.Option(3, "--reps", help="Repetitions per draft slot."),
    slots: Optional[str] = typer.Option(
        None, "--slots", help="Comma-separated draft slots to test. Default is all."
    ),
    sims: int = typer.Option(120, "--sims", help="Simulations per pick while drafting."),
    rounds: int = typer.Option(15, "--rounds", help="Rounds per draft."),
    opponent: str = typer.Option("adp", "--opponent", help="Strategy the other seats use."),
) -> None:
    """Replay a finished season to see how the engine would have drafted.

    Teams draft knowing only that season's preseason projections and ADP, then
    rosters are scored on what really happened. Every strategy faces identical
    drafts, so only the focal seat's choices differ.
    """
    from .backtest import prepare, report, run

    cfg = load_config()
    league_id = league_id or cfg.get("league_id")
    if not league_id:
        raise typer.BadParameter("need a league id to take the scoring rules from")
    chosen = [int(x) for x in slots.split(",")] if slots else None

    with SleeperClient() as client:
        league_data = client.league(league_id)
        if not league_data:
            raise typer.BadParameter(f"no Sleeper league with id {league_id!r}")
        league = LeagueSettings.from_api(league_data)
        console.print(f"[dim]{league.name}: {league.describe()}[/]")
        with console.status(f"loading {season} projections and results…"):
            players, replacement, actual = prepare(client, league, season)
        total = reps * len(chosen or range(league.teams)) * 4
        done = {"n": 0}
        with Progress(
            SpinnerColumn(), TextColumn("{task.description}"), BarColumn(),
            TextColumn("{task.completed}/{task.total}"), console=console,
        ) as bar:
            task = bar.add_task("drafting", total=total)

            def tick(rep, slot, strategy):
                done["n"] += 1
                bar.update(task, completed=done["n"],
                           description=f"rep {rep + 1} slot {slot} {strategy}")

            results = run(
                league, players, replacement, actual, reps=reps, slots=chosen,
                rounds=rounds, cfg=RolloutConfig(sims=sims), opponent=opponent,
                progress=tick,
            )
    console.print()
    console.print(report(results, season))


def _session(client, username, league_id, draft_id, season, slot, overrides=None,
             consensus=True):
    opts = _opts(username, league_id, draft_id, season, slot, overrides)
    opts["consensus"] = consensus
    try:
        return build_session(client, **opts)
    except SleeperError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc


def _planning_week(client: SleeperClient) -> int:
    """The next week you can still change.

    Sleeper reports two of these. `display_week` is the week the app is
    *showing*, and it stays on the week just played until the next one kicks
    off - on the Monday of week 2 it still says 1. That week's lineups are
    locked and its points are banked, so planning against it values games that
    are already over. `week` is the week football is moving into, which is the
    only one a lineup or a waiver claim can still affect, so it leads here and
    `display_week` is a fallback for the off-season.
    """
    state = client.state()
    return int(state.get("week") or state.get("display_week") or 1)


def _season_session(client, username, league_id, season, roster_id, overrides=None,
                    consensus=True):
    cfg = load_config()
    try:
        return build_season_session(
            client,
            username=username or cfg.get("username"),
            user_id=cfg.get("user_id"),
            league_id=league_id or cfg.get("league_id"),
            season=season or cfg.get("season"),
            roster_id=roster_id,
            overrides=overrides or cfg.get("overrides"),
            consensus=consensus,
        )
    except SleeperError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc


def _watch_strategies(strategy: str, objective: str) -> tuple[str, list[str]]:
    """Which strategy the board is ordered by, and which rank fast enough to
    paint at once.

    The primary must be one the board can be drawn from, so it is either in the
    fast list or it is simulate, which the caller waits on. Under --objective
    win only simulate can measure a share of the title odds, so the closed-form
    two are not run at all.
    """
    if objective == "win":
        return "simulate", []
    return strategy, ["lineup", "vona"]


def _rank(session, state, roster_id, strategy: str, limit: int, sims: int,
          risk: float | None, objective: str) -> list:
    """Rank one strategy against an explicit draft state.

    The state and roster id are passed in rather than read off the session so
    that simulate can run on a worker thread against a snapshot, while the main
    loop keeps polling and rebinding the session's own state.
    """
    picks = state.my_upcoming_picks(roster_id, limit=8) if roster_id is not None else []
    return recommend(
        session.league, state, session.players, session.replacement,
        roster_id, picks, limit=limit,
        cfg=RolloutConfig(sims=sims, risk=risk, objective=objective, strategy=strategy),
    )


def _watch_screen(session, results: dict, primary: str, limit: int, interval: float,
                  error: str | None, sim: dict):
    picks = session.my_picks(limit=8)
    made = len(session.state.picks)
    status = ui.freshness(
        made,
        session.fetched_at,
        session.changed_at,
        edge_age=session.edge_age,
        interval=interval,
        error=error,
    )
    if primary != "simulate":
        status.append_text(
            ui.simulate_note(made, sim["ranked_at"], sim["started"], sim["error"])
        )
    stale = ()
    if "simulate" in results and sim["ranked_at"] != made:
        stale = ("simulate",)
    # A failed rollout with nothing to show drops its column: the red status
    # line carries the error, where an ellipsis would imply work still running.
    failed_cold = sim["error"] and "simulate" not in results
    pending = ("simulate",) if primary != "simulate" and not failed_cold else ()
    return ui.build_screen(
        session.league,
        session.state,
        results[primary],
        session.my_players(),
        picks,
        session.available(),
        session.by_id,
        session.roster_names,
        session.on_clock(),
        console.width,
        status=status,
        alt=results,
        primary=primary,
        pending=pending,
        stale=stale,
    )


def _screen(session, limit: int, sims: int = 300, risk: float | None = None,
            objective: str = "points", strategy: str = "vona"):
    # Beating the field can only be judged by simulating the other rosters.
    if objective == "win":
        strategy = "simulate"
    picks = session.my_picks(limit=8)
    recs = recommend(
        session.league,
        session.state,
        session.players,
        session.replacement,
        session.my_roster_id,
        picks,
        limit=limit,
        cfg=RolloutConfig(sims=sims, risk=risk, objective=objective, strategy=strategy),
    )
    if session.my_roster_id is None:
        console.print(
            Text(
                "Could not tell which team is yours — pass --slot to fix the roster view.",
                style="yellow",
            )
        )
    return ui.build_screen(
        session.league,
        session.state,
        recs,
        session.my_players(),
        picks,
        session.available(),
        session.by_id,
        session.roster_names,
        session.on_clock(),
        console.width,
    )


if __name__ == "__main__":
    app()
