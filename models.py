"""
models.py
---------
The database schema. Five tables that mirror the data flow:

  Match        - one row per scheduled match (who/where/when/tier)
  Prediction   - the model's pre-match probability + value vs the book
  LiveState    - the current score for a live match (one row per match)
  StatSnapshot - periodic stat readings during a match (history of the panel)

This is deliberately small. It's the backbone you grow, not the finished thing.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base


class Match(Base):
    __tablename__ = "matches"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_match_id: Mapped[str] = mapped_column(String(64), index=True)
    tier: Mapped[str] = mapped_column(String(16), index=True)       # ATP/WTA/CHALLENGER/ITF
    tournament: Mapped[str] = mapped_column(String(128))
    surface: Mapped[str] = mapped_column(String(16))
    player_a: Mapped[str] = mapped_column(String(96))
    player_b: Mapped[str] = mapped_column(String(96))
    scheduled: Mapped[datetime] = mapped_column(DateTime, index=True)
    best_of: Mapped[int] = mapped_column(Integer, default=3)
    status: Mapped[str] = mapped_column(String(16), default="scheduled", index=True)
    # new fields for the richer UI
    event_time: Mapped[str | None] = mapped_column(String(8), nullable=True)      # "13:30" CT
    tournament_key: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    round: Mapped[str | None] = mapped_column(String(48), nullable=True)
    player_a_key: Mapped[str | None] = mapped_column(String(32), nullable=True)
    player_b_key: Mapped[str | None] = mapped_column(String(32), nullable=True)
    prominence: Mapped[float] = mapped_column(Float, default=0.0, index=True)     # for "biggest matches"
    weather: Mapped[str | None] = mapped_column(String(160), nullable=True)
    weather_effect: Mapped[str | None] = mapped_column(String(240), nullable=True)

    prediction: Mapped["Prediction"] = relationship(back_populates="match", uselist=False)
    live: Mapped["LiveState"] = relationship(back_populates="match", uselist=False)

    __table_args__ = (UniqueConstraint("provider_match_id", name="uq_provider_match"),)


class Prediction(Base):
    __tablename__ = "predictions"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    prob_a: Mapped[float] = mapped_column(Float)            # model: P(player_a wins)
    fair_prob_a: Mapped[float | None] = mapped_column(Float, nullable=True)   # de-vigged book
    edge_a: Mapped[float | None] = mapped_column(Float, nullable=True)        # model - fair
    confident: Mapped[bool] = mapped_column(default=True)   # legacy flag
    confidence: Mapped[str] = mapped_column(String(8), default="high")  # high|medium|low
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    match: Mapped["Match"] = relationship(back_populates="prediction")


class LiveState(Base):
    __tablename__ = "live_state"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True, unique=True)
    sets_a: Mapped[str] = mapped_column(String(32), default="")   # "6,3,2"
    sets_b: Mapped[str] = mapped_column(String(32), default="")
    game_a: Mapped[str] = mapped_column(String(4), default="0")
    game_b: Mapped[str] = mapped_column(String(4), default="0")
    server: Mapped[str] = mapped_column(String(1), default="a")
    status: Mapped[str] = mapped_column(String(16), default="scheduled")
    winner: Mapped[str | None] = mapped_column(String(1), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    match: Mapped["Match"] = relationship(back_populates="live")


class StatSnapshot(Base):
    __tablename__ = "stat_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    # store the whole stats payload as JSON text; small and flexible.
    payload: Mapped[str] = mapped_column(Text)


class MatchAnalysis(Base):
    """The auto-generated writeup + the weather summary it was based on."""
    __tablename__ = "match_analysis"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True, unique=True)
    writeup: Mapped[str] = mapped_column(Text)
    weather: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PickResult(Base):
    """
    A settled prediction, logged once per game so accuracy is stable and
    per-sport. Survives as long as the database does — for a true rolling
    30-day number across restarts, point DATABASE_URL at a persistent
    Postgres (e.g. Neon/Supabase free tier); on ephemeral disk it resets.
    """
    __tablename__ = "pick_results"

    id: Mapped[int] = mapped_column(primary_key=True)
    sport: Mapped[str] = mapped_column(String(10), index=True)   # tennis|mlb|nba|nfl
    ref: Mapped[str] = mapped_column(String(40), index=True)     # match/game id
    settled_date: Mapped[datetime] = mapped_column(DateTime, index=True)
    prob: Mapped[float | None] = mapped_column(Float, nullable=True)  # model P(pick wins), for edge/wager tracking
    subcat: Mapped[str | None] = mapped_column(String(16), nullable=True)  # sub-league (tennis tour: ATP/WTA/CHALLENGER/ITF)
    predicted: Mapped[str] = mapped_column(String(8))            # who we picked
    actual: Mapped[str] = mapped_column(String(8))               # who won
    correct: Mapped[bool] = mapped_column()
    # Betting metrics (populated when an odds source is configured).
    taken_odds: Mapped[int | None] = mapped_column(nullable=True)
    close_odds: Mapped[int | None] = mapped_column(nullable=True)

    __table_args__ = (UniqueConstraint("sport", "ref", name="uq_sport_ref"),)


class ATSResult(Base):
    """
    A settled AGAINST-THE-SPREAD result, graded vs the OPENING line (the first
    spread we recorded for the game). Deliberately separate from PickResult
    (straight-up accuracy) — ATS is its own metric: can the model beat the number.

    Grading: the model's projected margin picks a side relative to the opening
    spread; after the game, the actual margin is compared to that same opening
    spread. cover = our side beat the number; push = landed exactly on it
    (excluded from win%); no = missed.
    """
    __tablename__ = "ats_results"

    id: Mapped[int] = mapped_column(primary_key=True)
    sport: Mapped[str] = mapped_column(String(10), index=True)
    ref: Mapped[str] = mapped_column(String(40), index=True)
    settled_date: Mapped[datetime] = mapped_column(DateTime, index=True)
    subcat: Mapped[str | None] = mapped_column(String(16), nullable=True)
    open_spread: Mapped[float] = mapped_column(Float)        # home-relative opening line
    model_margin: Mapped[float] = mapped_column(Float)       # model's projected margin (home-relative)
    actual_margin: Mapped[float] = mapped_column(Float)      # final margin (home-relative)
    pick_side: Mapped[str] = mapped_column(String(8))        # 'home'/'away' the model took ATS
    result: Mapped[str] = mapped_column(String(8))           # 'cover'/'no'/'push'
    covered: Mapped[bool] = mapped_column()                  # True only on a cover (push=False)
    home_name: Mapped[str | None] = mapped_column(String(80), nullable=True)   # for the public log
    away_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # The same game graded at the CLOSING number (last spread the board showed
    # before kickoff), side from the locked pregame projection vs that number.
    # This is what each game card shows once it's final (Dec 24, 2026): the
    # card shows the pick at the current number all day, so grading it at the
    # opener made a pick shown as +6.5 lose at +2.5. The opener grade above
    # stays for the historical record and the model's calibration.
    close_spread: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_side: Mapped[str | None] = mapped_column(String(8), nullable=True)
    close_result: Mapped[str | None] = mapped_column(String(8), nullable=True)

    __table_args__ = (UniqueConstraint("sport", "ref", name="uq_ats_sport_ref"),)


class PostedPlay(Base):
    """
    A play exactly as Line Logic POSTED it: locked the first time it qualified
    as a value play (real price, real edge), never edited, then graded at the
    posted price and stake. This is the betting record a subscriber could have
    actually followed, and what Today's Plays and play alerts read from.
    """
    __tablename__ = "posted_plays"

    id: Mapped[int] = mapped_column(primary_key=True)
    play_date: Mapped[datetime] = mapped_column(DateTime, index=True)   # slate date (CT)
    sport: Mapped[str] = mapped_column(String(10), index=True)
    ref: Mapped[str] = mapped_column(String(40), index=True)
    kind: Mapped[str] = mapped_column(String(12))            # 'spread' | 'moneyline'
    side: Mapped[str | None] = mapped_column(String(80), nullable=True)
    pick: Mapped[str] = mapped_column(String(160))
    match: Mapped[str | None] = mapped_column(String(200), nullable=True)
    event_time: Mapped[str | None] = mapped_column(String(40), nullable=True)
    league: Mapped[str | None] = mapped_column(String(60), nullable=True)
    price: Mapped[int] = mapped_column()                     # American odds taken
    line: Mapped[float | None] = mapped_column(Float, nullable=True)   # spread on the picked side
    prob: Mapped[float] = mapped_column(Float)               # model prob (cover/win) at posting
    edge_pct: Mapped[float] = mapped_column(Float)
    stake_u: Mapped[float] = mapped_column(Float)
    posted_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    # "Playable to": the worst number the play still qualifies at (spread line at
    # -110, or moneyline price) and the model's own fair line. Guidance for the
    # reader, not part of the locked record (see ledger.FIELDS).
    buy_line: Mapped[float | None] = mapped_column(Float, nullable=True)
    buy_price: Mapped[int | None] = mapped_column(nullable=True)
    model_line: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Why the play went out at reduced stake (its kind of read has lost to the
    # closing line), or None. Plays are never removed for this.
    caution: Mapped[str | None] = mapped_column(String(240), nullable=True)

    __table_args__ = (UniqueConstraint("sport", "ref", "kind", name="uq_posted_play"),)


class TrackedBet(Base):
    """A bet a visitor tracked from a game (tracker.py): market, side, line and
    price filled in from the board, graded automatically from the final score.
    owner = 'u:<user id>' when signed in, else 'd:<device id>' (sync code)."""
    __tablename__ = "tracked_bets"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(String(80), index=True)
    sport: Mapped[str] = mapped_column(String(10), index=True)
    ref: Mapped[str] = mapped_column(String(40), index=True)
    market: Mapped[str] = mapped_column(String(12))          # spread | moneyline | total
    side: Mapped[str] = mapped_column(String(8))             # home | away | over | under | draw
    line: Mapped[float | None] = mapped_column(Float, nullable=True)
    odds: Mapped[int] = mapped_column(Integer)
    book: Mapped[str | None] = mapped_column(String(40), nullable=True)
    stake_u: Mapped[float] = mapped_column(Float)
    label: Mapped[str] = mapped_column(String(120))
    match: Mapped[str | None] = mapped_column(String(160), nullable=True)
    start_iso: Mapped[str | None] = mapped_column(String(32), nullable=True)
    game_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    status: Mapped[str] = mapped_column(String(8), default="pending", index=True)
    final: Mapped[str | None] = mapped_column(String(40), nullable=True)
    close_line: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_odds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    graded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class LedgerEntry(Base):
    """
    Append-only, hash-chained public record of every posted play (ledger.py).
    Each entry's hash = sha256(previous hash + "|" + payload), so changing,
    deleting or back-dating any play after the fact breaks every hash after it.
    kind: 'post' (a play as posted) | 'amend' (its posted fields changed later)
    | 'void' (removed after posting). Rows are never updated or deleted.
    """
    __tablename__ = "ledger_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(8))
    play_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    payload: Mapped[str] = mapped_column(Text)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class LedgerAnchor(Base):
    """The ledger's head hash as published outside our database each day
    (Discord), so the record can be checked against a copy we don't control."""
    __tablename__ = "ledger_anchors"

    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[str] = mapped_column(String(10), unique=True)
    seq: Mapped[int] = mapped_column(Integer)
    hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    channel: Mapped[str | None] = mapped_column(String(20), nullable=True)


class ProjectionLog(Base):
    """Append-only history of the model's read on a game: every time the margin
    or the market moves enough (or every few hours), a new row. Never edited,
    so 'what did the model say at 9 AM vs right before tip-off' is answerable."""
    __tablename__ = "projection_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    sport: Mapped[str] = mapped_column(String(10), index=True)
    ref: Mapped[str] = mapped_column(String(40), index=True)
    at: Mapped[datetime] = mapped_column(DateTime, index=True)
    margin: Mapped[float | None] = mapped_column(Float, nullable=True)       # home-relative
    prob_home: Mapped[float | None] = mapped_column(Float, nullable=True)
    spread_home: Mapped[float | None] = mapped_column(Float, nullable=True)
    total: Mapped[float | None] = mapped_column(Float, nullable=True)
    ml_home: Mapped[int | None] = mapped_column(nullable=True)
    ml_away: Mapped[int | None] = mapped_column(nullable=True)
    model_version: Mapped[str | None] = mapped_column(String(12), nullable=True)


class PregameLock(Base):
    """
    The model's pick as it stood BEFORE the game: side, win probability and
    projected margin, refreshed on every pre-game view and frozen once the game
    starts. Grading uses this, never a projection recomputed after the result
    (post-game records/ratings already contain the result — look-ahead).
    """
    __tablename__ = "pregame_locks"

    id: Mapped[int] = mapped_column(primary_key=True)
    sport: Mapped[str] = mapped_column(String(10), index=True)
    ref: Mapped[str] = mapped_column(String(40), index=True)
    side: Mapped[str] = mapped_column(String(8))
    prob: Mapped[float | None] = mapped_column(Float, nullable=True)
    exp_margin: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    home_key: Mapped[str | None] = mapped_column(String(80), nullable=True)   # see OddsSnapshot.home_key
    away_key: Mapped[str | None] = mapped_column(String(80), nullable=True)

    __table_args__ = (UniqueConstraint("sport", "ref", name="uq_pregame_sport_ref"),)


class ATSPlay(Base):
    """
    A RECOMMENDED spread play, logged BEFORE the game the first time the model
    rates it LEAN or better (cover edge >= 2% over -110, not a CHECK LINE
    game). From the cutover on, the official spread record grades only these —
    the side and opening number exactly as they were posted.
    """
    __tablename__ = "ats_plays"

    id: Mapped[int] = mapped_column(primary_key=True)
    sport: Mapped[str] = mapped_column(String(10), index=True)
    ref: Mapped[str] = mapped_column(String(40), index=True)
    side: Mapped[str] = mapped_column(String(8))              # 'home'/'away'
    open_spread: Mapped[float] = mapped_column(Float)         # home-relative opener
    cover_prob: Mapped[float] = mapped_column(Float)
    edge_pct: Mapped[float] = mapped_column(Float)
    logged_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    home_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    away_name: Mapped[str | None] = mapped_column(String(80), nullable=True)

    __table_args__ = (UniqueConstraint("sport", "ref", name="uq_ats_play_sport_ref"),)


class PropResult(Base):
    """
    A settled PLAYER PROP: what the model projected, the book's line, which side
    the model leaned, and what the player actually did.

    DELIBERATELY SEPARATE from PickResult: prop performance is tracked so we can
    see whether the projection model is any good, but it does NOT feed the site's
    win/loss record, units, or ROI. It's a model-quality scoreboard, not a betting
    record.
    """
    __tablename__ = "prop_results"

    id: Mapped[int] = mapped_column(primary_key=True)
    sport: Mapped[str] = mapped_column(String(10), index=True)
    game_ref: Mapped[str] = mapped_column(String(40), index=True)
    settled_date: Mapped[datetime] = mapped_column(DateTime, index=True)
    player: Mapped[str] = mapped_column(String(80), index=True)
    stat: Mapped[str] = mapped_column(String(24))              # Points|Rebounds|Strikeouts...
    line: Mapped[float] = mapped_column(Float)                 # book line
    projection: Mapped[float] = mapped_column(Float)           # model's number
    lean: Mapped[str] = mapped_column(String(6))               # OVER|UNDER
    actual: Mapped[float | None] = mapped_column(Float, nullable=True)   # what they did
    correct: Mapped[bool | None] = mapped_column(nullable=True)          # lean hit? (None = push)
    odds: Mapped[int | None] = mapped_column(nullable=True)    # price on the leaned side
    other_odds: Mapped[int | None] = mapped_column(nullable=True)  # price on the other side (no-vig math)
    # The number when we FIRST showed the prop (never overwritten), so the
    # closing-line test can ask: did the market move toward the model's side?
    # line/odds/other_odds above keep refreshing until tip and freeze there,
    # so they are the close.
    open_line: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_over: Mapped[int | None] = mapped_column(nullable=True)
    open_under: Mapped[int | None] = mapped_column(nullable=True)
    open_proj: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_lean: Mapped[str | None] = mapped_column(String(6), nullable=True)
    open_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    close_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (UniqueConstraint("sport", "game_ref", "player", "stat",
                                       name="uq_prop_ref"),)


class PropSnapshot(Base):
    """Append-only time series of a prop's MODEL PROJECTION, so we can show how a
    player's projection has moved over time (projection-movement tracking). One
    row per meaningful change per (player, stat); separate from PropResult, which
    keeps a single graded row. `stat` holds the projection key (e.g. 'rec_yds')."""
    __tablename__ = "prop_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    sport: Mapped[str] = mapped_column(String(10), index=True)
    game_ref: Mapped[str] = mapped_column(String(40), index=True)
    player: Mapped[str] = mapped_column(String(80), index=True)
    stat: Mapped[str] = mapped_column(String(32))
    projection: Mapped[float] = mapped_column(Float)
    line: Mapped[float | None] = mapped_column(Float, nullable=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class LadderState(Base):
    """
    The running state of the daily Ladder Challenge: $10 rolled through up to 10
    winning legs, resetting to rung 1 on any loss. There's exactly one active row.
    Its own record — completely separate from the pick record and prop record.
    """
    __tablename__ = "ladder_state"

    id: Mapped[int] = mapped_column(primary_key=True)
    rung: Mapped[int] = mapped_column(default=1)                 # 1..10
    bankroll: Mapped[float] = mapped_column(Float, default=10.0)
    start_bankroll: Mapped[float] = mapped_column(Float, default=10.0)
    attempt: Mapped[int] = mapped_column(default=1)              # which run we're on
    best_rung_ever: Mapped[int] = mapped_column(default=0)
    best_bankroll_ever: Mapped[float] = mapped_column(Float, default=10.0)
    completed_runs: Mapped[int] = mapped_column(default=0)       # times all 10 hit
    updated: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class LadderLeg(Base):
    """One day's ladder pick + its outcome. The public history of the challenge."""
    __tablename__ = "ladder_legs"

    id: Mapped[int] = mapped_column(primary_key=True)
    pick_date: Mapped[datetime] = mapped_column(DateTime, index=True)
    attempt: Mapped[int] = mapped_column(default=1)
    rung: Mapped[int] = mapped_column(default=1)
    sport: Mapped[str] = mapped_column(String(10))
    game_ref: Mapped[str] = mapped_column(String(40), index=True)
    pick: Mapped[str] = mapped_column(String(160))
    odds: Mapped[int | None] = mapped_column(nullable=True)
    edge_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    stake: Mapped[float] = mapped_column(Float, default=10.0)
    to_return: Mapped[float] = mapped_column(Float, default=0.0)
    result: Mapped[str | None] = mapped_column(String(6), nullable=True)   # win|loss|push|void
    settled: Mapped[bool] = mapped_column(default=False)


class PickLog(Base):
    """
    Records which picks were SHOWN in each view (free / best) on a given day,
    so we can report each view's own W/L and rolling accuracy honestly —
    only counting picks that view actually surfaced.
    """
    __tablename__ = "pick_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    view: Mapped[str] = mapped_column(String(8), index=True)     # free | best
    sport: Mapped[str] = mapped_column(String(10))
    ref: Mapped[str] = mapped_column(String(40))
    shown_date: Mapped[datetime] = mapped_column(DateTime, index=True)
    prob: Mapped[float | None] = mapped_column(Float, nullable=True)  # model P(pick wins), for calibration

    __table_args__ = (UniqueConstraint("view", "sport", "ref", "shown_date",
                                       name="uq_view_pick_day"),)



class LockedPickSet(Base):
    """The exact set of picks a view (free) locked for a given day, stored as
    JSON so the list stays stable all day and the recorded W/L matches what is
    shown — even after the games finish and roll off the live board."""
    __tablename__ = "locked_pick_set"

    id: Mapped[int] = mapped_column(primary_key=True)
    view: Mapped[str] = mapped_column(String(8), index=True)        # free | best
    pick_date: Mapped[datetime] = mapped_column(DateTime, index=True)
    payload: Mapped[str] = mapped_column(Text)                      # JSON list of picks
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class OddsSnapshot(Base):
    """
    Captures the market line for a pick over time so we can record the odds we
    'took' (first sighting) and the closing line (last sighting before start).
    One row per (sport, ref); updated as the line moves. When the game settles,
    these feed taken_odds/close_odds on PickResult.
    """
    __tablename__ = "odds_snapshot"

    id: Mapped[int] = mapped_column(primary_key=True)
    sport: Mapped[str] = mapped_column(String(10), index=True)
    ref: Mapped[str] = mapped_column(String(40), index=True)
    side: Mapped[str] = mapped_column(String(8))          # 'home'/'away' the pick is on
    open_odds: Mapped[int | None] = mapped_column(nullable=True)   # first seen
    last_odds: Mapped[int | None] = mapped_column(nullable=True)   # most recent
    # Opening SPREAD (home-relative points, e.g. -6.5 = home favored by 6.5),
    # frozen at first sighting — this is the "opening line" ATS grades against.
    # Kept separate from open_odds (which is the moneyline). last_spread tracks
    # movement for optional closing-line context.
    open_spread: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_spread: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The model's read AT THE OPEN (first sighting), never overwritten: the
    # strict closing-line test scores this, not the final pre-game read (which
    # already knows the news that moved the line). Both moneyline prices too, so
    # either side's close is known and the juice can be removed.
    open_margin: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_prob_home: Mapped[float | None] = mapped_column(Float, nullable=True)
    ml_home_open: Mapped[int | None] = mapped_column(nullable=True)
    ml_away_open: Mapped[int | None] = mapped_column(nullable=True)
    ml_home_last: Mapped[int | None] = mapped_column(nullable=True)
    ml_away_last: Mapped[int | None] = mapped_column(nullable=True)
    prob: Mapped[float | None] = mapped_column(Float, nullable=True)  # model P(pick) at snapshot — durable edge/wager source
    subcat: Mapped[str | None] = mapped_column(String(16), nullable=True)  # sub-league tag (tennis tour) carried to settle
    first_seen: Mapped[datetime] = mapped_column(DateTime)
    last_seen: Mapped[datetime] = mapped_column(DateTime)
    # Which team was home when these home-relative numbers were stored
    # (normalized names). Feeds sometimes swap home/away on neutral-site games;
    # main._orient_guard re-orients every stored row when that happens.
    home_key: Mapped[str | None] = mapped_column(String(80), nullable=True)
    away_key: Mapped[str | None] = mapped_column(String(80), nullable=True)

    __table_args__ = (UniqueConstraint("sport", "ref", name="uq_odds_sport_ref"),)


class GameCache(Base):
    """
    Hybrid-ORM persistence for team-sport games (mlb/nba/nfl/ncaabb/nhl).

    The providers fetch live from ESPN (with a short in-memory cache); this
    table is a WRITE-THROUGH copy of each board, so game state + the model's
    prediction persist for history/analytics and as a foundation for a future
    read-fallback when a live fetch comes back empty. One row per (sport, ref),
    upserted as the game updates from scheduled -> live -> final.
    """
    __tablename__ = "game_cache"

    id: Mapped[int] = mapped_column(primary_key=True)
    sport: Mapped[str] = mapped_column(String(10), index=True)     # mlb|nba|nfl|ncaabb|nhl
    ref: Mapped[str] = mapped_column(String(40), index=True)       # provider game id
    game_date: Mapped[str] = mapped_column(String(10), index=True) # YYYY-MM-DD (Central)
    status: Mapped[str] = mapped_column(String(16), default="scheduled", index=True)
    payload: Mapped[str] = mapped_column(Text)                     # JSON of the game dict
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (UniqueConstraint("sport", "ref", name="uq_gamecache_sport_ref"),)


class ParlaySlip(Base):
    """
    A LOCKED parlay for a given day. Built once (on first view) and frozen so
    the legs/odds don't drift through the day. Graded once every leg's game has
    settled (all legs win => parlay wins). Stake is by leg count: 2 legs = 1.0u,
    3 legs = 0.75u, 4 legs = 0.5u. units_pl is the realized unit P&L.
    """
    __tablename__ = "parlay_slips"

    id: Mapped[int] = mapped_column(primary_key=True)
    slip_date: Mapped[datetime] = mapped_column(DateTime, index=True)
    name: Mapped[str] = mapped_column(String(24))                  # "Safe Two" etc
    leg_count: Mapped[int] = mapped_column()
    stake_units: Mapped[float] = mapped_column()
    decimal_odds: Mapped[float] = mapped_column()
    american: Mapped[int | None] = mapped_column(nullable=True)
    model_prob: Mapped[float] = mapped_column()
    legs_json: Mapped[str] = mapped_column(Text)                   # full frozen parlay dict
    result: Mapped[str] = mapped_column(String(8), default="pending", index=True)  # pending|win|loss
    units_pl: Mapped[float | None] = mapped_column(nullable=True)
    settled_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (UniqueConstraint("slip_date", "name", name="uq_parlay_day_name"),)


class GolfMatchupPick(Base):
    """
    A DataGolf 3-ball matchup we tracked for ROI. Recorded at tee-off with the
    model favorite (lowest DataGolf odds) and the best book price on that player;
    graded once the round's scores are in (lowest round score wins the 3-ball).
    On settle it also writes a PickResult(sport="golf") so it flows into the
    rolling 30-day units/ROI alongside every other sport. One row per matchup.
    """
    __tablename__ = "golf_matchup_picks"

    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(String(64), index=True, unique=True)
    tour: Mapped[str] = mapped_column(String(12))
    event: Mapped[str] = mapped_column(String(80))
    round_num: Mapped[int] = mapped_column(Integer, index=True)
    p1: Mapped[str] = mapped_column(String(48))      # normalized 'first last'
    p2: Mapped[str] = mapped_column(String(48))
    p3: Mapped[str] = mapped_column(String(48))
    fav_id: Mapped[str] = mapped_column(String(12))  # DataGolf dg_id of the favorite
    fav_name: Mapped[str] = mapped_column(String(48))
    fav_slot: Mapped[str] = mapped_column(String(2))  # p1|p2|p3
    taken_odds: Mapped[int] = mapped_column(Integer)  # american, best book on the fav
    edge: Mapped[float | None] = mapped_column(Float, nullable=True)  # model% - market% at record time (pts)
    s1: Mapped[float | None] = mapped_column(Float, nullable=True)  # snapshotted round score per slot
    s2: Mapped[float | None] = mapped_column(Float, nullable=True)
    s3: Mapped[float | None] = mapped_column(Float, nullable=True)
    recorded_date: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    settled: Mapped[bool] = mapped_column(default=False, index=True)
    result: Mapped[str | None] = mapped_column(String(8), nullable=True)  # win|loss|push
    settled_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class User(Base):
    """A registered account. Passwords are stored ONLY as a PBKDF2-HMAC-SHA256
    hash with a per-user salt — never in plaintext. Email is optional."""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(120), nullable=True)
    pw_hash: Mapped[str] = mapped_column(String(200))
    pw_salt: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    # Line Logic Pro. pro_until is the single source of truth for access: Stripe
    # webhooks push it forward each paid period; an admin comp sets it directly.
    pro_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    plan_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    stripe_customer: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    stripe_sub: Mapped[str | None] = mapped_column(String(40), nullable=True)
    trial_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # the one free Pro week


class AuthSession(Base):
    """A login session: a random opaque token mapped to a user. Revocable by
    deleting the row; expires on its own after a set window."""
    __tablename__ = "auth_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class UserBet(Base):
    """A bet logged by a signed-in user, so their bankroll syncs across devices.
    Anonymous users keep their bets in the browser (localStorage) instead."""
    __tablename__ = "user_bets"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    date: Mapped[str] = mapped_column(String(12))
    sport: Mapped[str] = mapped_column(String(12))
    descr: Mapped[str] = mapped_column(String(200))
    odds: Mapped[int] = mapped_column(Integer)
    stake: Mapped[float] = mapped_column(Float)
    book: Mapped[str | None] = mapped_column(String(40), nullable=True)
    closing: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result: Mapped[str] = mapped_column(String(10), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class RecoveryCode(Base):
    """One-time recovery code per user, stored only as a hash. Lets a user reset
    a forgotten password without any email service — they prove ownership with
    the code shown to them at signup. Rotated on every successful reset."""
    __tablename__ = "recovery_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    code_hash: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class CapperPick(Base):
    """A pick tracked by a Discord member via /track. The market line is captured
    at track time; status is graded later against game results (same settling
    path as PickResult). Persists as long as the database does — use a persistent
    Postgres DATABASE_URL so tracked picks survive restarts."""
    __tablename__ = "capper_picks"

    id: Mapped[int] = mapped_column(primary_key=True)
    discord_user_id: Mapped[str] = mapped_column(String(32), index=True)
    discord_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sport: Mapped[str] = mapped_column(String(12), index=True)
    ref: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)  # match/game id, for grading
    match: Mapped[str] = mapped_column(String(200))          # "Texas Rangers @ Atlanta Braves"
    pick: Mapped[str] = mapped_column(String(200))           # "Atlanta Braves to win"
    market_odds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    market_type: Mapped[str] = mapped_column(String(8), default="ml", index=True)  # ml | total | spread
    line: Mapped[float | None] = mapped_column(Float, nullable=True)  # total/spread number; None for ml
    close_line: Mapped[float | None] = mapped_column(Float, nullable=True)  # closing total/spread number
    close_odds: Mapped[int | None] = mapped_column(Integer, nullable=True)  # closing price for the picked side
    close_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # when the close was frozen
    stake_units: Mapped[float] = mapped_column(Float, default=1.0)
    prob: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)  # pending|win|loss|push
    units_pl: Mapped[float | None] = mapped_column(Float, nullable=True)  # set at grading
    event_date: Mapped[str | None] = mapped_column(String(10), nullable=True)  # ISO game date
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    graded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class TournamentConfig(Base):
    """Single-row config for the active capper tournament. The tournament
    leaderboard counts only picks created at/after `start_at` (and before `end_at`
    if set), so 'resetting' the tournament is just moving `start_at` to now — the
    underlying picks and all-time stats are kept, only the board's window changes."""
    __tablename__ = "tournament_config"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    start_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    end_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PageView(Base):
    """A single first-party page view, logged by a tiny beacon on each page.
    Privacy-safe: no IP, no cookie, no user id — only our own path, the
    referrer HOST (not the full URL/query), and a day bucket for cheap
    grouping. Powers the self-owned /stats dashboard (no third-party
    analytics account needed). Resets with the DB on ephemeral disk; point
    DATABASE_URL at persistent Postgres to keep history."""
    __tablename__ = "page_views"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    day: Mapped[str] = mapped_column(String(10), index=True)        # YYYY-MM-DD (UTC)
    path: Mapped[str] = mapped_column(String(80), index=True)       # our own path, e.g. /nfl-predictions
    ref: Mapped[str | None] = mapped_column(String(60), nullable=True, index=True)  # referrer host only


class PushSub(Base):
    """A browser that opted in to play alerts (Web Push). No personal data: the
    push endpoint and its encryption keys only."""
    __tablename__ = "push_subs"

    id: Mapped[int] = mapped_column(primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(800), unique=True, index=True)
    p256dh: Mapped[str] = mapped_column(String(200))
    auth: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    last_sent: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fails: Mapped[int] = mapped_column(Integer, default=0)
    # JSON {"plays": bool, "results": bool}. None = subscribed before choices
    # existed: new plays only.
    prefs: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # The signed-in account that turned alerts on, if any: Pro members get the
    # full play in the alert, everyone else a "new play posted" teaser.
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ProjSnap(Base):
    """Projection history: one row each time a pregame game's model number or
    market number moved (proj_history.py). m_line is the model's own spread for
    the home side; k_* are the market (ESPN's book, else the odds board)."""
    __tablename__ = "proj_snaps"

    id: Mapped[int] = mapped_column(primary_key=True)
    sport: Mapped[str] = mapped_column(String(12), index=True)
    game_id: Mapped[str] = mapped_column(String(40), index=True)
    day: Mapped[str] = mapped_column(String(10))
    ts: Mapped[datetime] = mapped_column(DateTime, index=True)
    m_line: Mapped[float | None] = mapped_column(Float, nullable=True)
    m_total: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_home: Mapped[float | None] = mapped_column(Float, nullable=True)
    k_spread: Mapped[float | None] = mapped_column(Float, nullable=True)
    k_total: Mapped[float | None] = mapped_column(Float, nullable=True)
    ml_home: Mapped[float | None] = mapped_column(Float, nullable=True)
    ml_away: Mapped[float | None] = mapped_column(Float, nullable=True)


class LineWatch(Base):
    """Price Watch (Pro): a member names the number they want on a game and gets
    pinged when any tracked book reaches it. Spread and total watch the number,
    moneyline watches the price. Lives until it hits or the game starts."""
    __tablename__ = "line_watches"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    sport: Mapped[str] = mapped_column(String(12))
    game_id: Mapped[str] = mapped_column(String(40), index=True)
    day: Mapped[str] = mapped_column(String(10))            # slate date the board used
    market: Mapped[str] = mapped_column(String(10))         # spread | total | ml
    side: Mapped[str] = mapped_column(String(6))            # home | away | over | under
    target: Mapped[float] = mapped_column(Float)
    label: Mapped[str] = mapped_column(String(80))          # "Hornets -3"
    matchup: Mapped[str] = mapped_column(String(80))        # "WSH @ CHA"
    start_ts: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    start_line: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="watching")   # watching | hit | expired
    created_at: Mapped[datetime] = mapped_column(DateTime)
    cur_line: Mapped[float | None] = mapped_column(Float, nullable=True)
    cur_book: Mapped[str | None] = mapped_column(String(40), nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    hit_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    hit_line: Mapped[float | None] = mapped_column(Float, nullable=True)
    hit_book: Mapped[str | None] = mapped_column(String(40), nullable=True)
    notified: Mapped[int] = mapped_column(Integer, default=0)
    play_id: Mapped[int | None] = mapped_column(Integer, nullable=True)   # set when made from a posted play


class TennisLine(Base):
    """A tennis games handicap or total-games line, tracked from the first
    sighting to the start and graded from the set scores. Model-quality tracking
    (tennis_track.py): nothing here touches the posted-play record.

    Spreads are stored from player A's view (A = the book's home name): line -3.5
    means A gives 3.5 games. Totals: line = total games; side over/under.
    The model's side is LOCKED at the first sighting (open_*); last_* keep
    refreshing until the match starts and are the close."""
    __tablename__ = "tennis_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(String(80), index=True)
    market: Mapped[str] = mapped_column(String(8))               # spread | total
    tour: Mapped[str | None] = mapped_column(String(8), nullable=True)
    tournament: Mapped[str | None] = mapped_column(String(120), nullable=True)
    surface: Mapped[str | None] = mapped_column(String(12), nullable=True)
    best_of: Mapped[int] = mapped_column(Integer, default=3)
    start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    player_a: Mapped[str] = mapped_column(String(80))
    player_b: Mapped[str] = mapped_column(String(80))
    profile_weight: Mapped[float | None] = mapped_column(Float, nullable=True)

    open_side: Mapped[str] = mapped_column(String(6))            # a | b | over | under
    open_line: Mapped[float] = mapped_column(Float)
    open_price_1: Mapped[int] = mapped_column(Integer)           # A / over
    open_price_2: Mapped[int] = mapped_column(Integer)           # B / under
    open_ml_a: Mapped[int | None] = mapped_column(Integer, nullable=True)
    open_ml_b: Mapped[int | None] = mapped_column(Integer, nullable=True)
    open_p: Mapped[float] = mapped_column(Float)                 # model P(side wins), ex-push
    open_push: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_p_generic: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_mkt: Mapped[float] = mapped_column(Float)               # no-vig market P(side)
    open_ev: Mapped[float] = mapped_column(Float)                # EV per 1u at the price
    open_at: Mapped[datetime] = mapped_column(DateTime)

    last_line: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_price_1: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_price_2: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_ml_a: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_ml_b: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_side: Mapped[str | None] = mapped_column(String(6), nullable=True)   # model's side at the close
    last_ev: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    games_a: Mapped[int | None] = mapped_column(Integer, nullable=True)
    games_b: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result: Mapped[str | None] = mapped_column(String(6), nullable=True)      # win|loss|push|void
    graded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (UniqueConstraint("ref", "market", name="uq_tennis_line"),)



# ---------------------------------------------------------------- table tennis
class TTPlayer(Base):
    """Table tennis player (tt_feed.py). id is the feed's own player id."""
    __tablename__ = "tt_players"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(80), index=True)


class TTMatch(Base):
    """One table tennis match. sc is every set from A's side: "11-7 9-11 11-5".
    ml_*, hcp_a/hcp_b and tot_o/tot_u are decimal prices, hcp is A's handicap,
    tot the total points line, all last seen before the first point."""
    __tablename__ = "tt_matches"

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=False)
    ts: Mapped[int] = mapped_column(Integer, index=True)          # start, epoch seconds
    lg: Mapped[int] = mapped_column(Integer)
    a: Mapped[int] = mapped_column(Integer)
    b: Mapped[int] = mapped_column(Integer)
    st: Mapped[int] = mapped_column(Integer, default=0)           # 0 scheduled, 3 finished, 4+ off/retired
    sa: Mapped[int] = mapped_column(Integer, default=0)
    sb: Mapped[int] = mapped_column(Integer, default=0)
    sc: Mapped[str] = mapped_column(String(80), default="")
    tries: Mapped[int] = mapped_column(Integer, default=0)        # detail lookups for missing set scores
    ml_a: Mapped[float | None] = mapped_column(Float, nullable=True)
    ml_b: Mapped[float | None] = mapped_column(Float, nullable=True)
    hcp: Mapped[float | None] = mapped_column(Float, nullable=True)
    hcp_a: Mapped[float | None] = mapped_column(Float, nullable=True)
    hcp_b: Mapped[float | None] = mapped_column(Float, nullable=True)
    tot: Mapped[float | None] = mapped_column(Float, nullable=True)
    tot_o: Mapped[float | None] = mapped_column(Float, nullable=True)
    tot_u: Mapped[float | None] = mapped_column(Float, nullable=True)
    odds_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (Index("ix_tt_a_ts", "a", "ts"), Index("ix_tt_b_ts", "b", "ts"),
                      Index("ix_tt_lg_ts", "lg", "ts"))


class TTState(Base):
    """Where the history download is up to (tt_feed.py)."""
    __tablename__ = "tt_state"

    k: Mapped[str] = mapped_column(String(40), primary_key=True)
    v: Mapped[str] = mapped_column(String(200))


class TTRead(Base):
    """What tt_model.py said about a match, locked at the start and graded at
    the end. Shown on the match page; not part of the posted-plays record."""
    __tablename__ = "tt_reads"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    ts: Mapped[int] = mapped_column(Integer, index=True)
    lg: Mapped[int] = mapped_column(Integer)
    made_at: Mapped[int] = mapped_column(Integer)
    n_a: Mapped[int] = mapped_column(Integer)
    n_b: Mapped[int] = mapped_column(Integer)
    p_a: Mapped[float] = mapped_column(Float)                     # model P(A wins)
    mkt_a: Mapped[float | None] = mapped_column(Float, nullable=True)   # no-vig market P(A wins)
    exp_tot: Mapped[float | None] = mapped_column(Float, nullable=True)
    tot: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_over: Mapped[float | None] = mapped_column(Float, nullable=True)
    ml_side: Mapped[str | None] = mapped_column(String(2), nullable=True)     # a | b when the edge clears the bar
    ml_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    tot_side: Mapped[str | None] = mapped_column(String(6), nullable=True)    # over | under
    tot_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    win_a: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ml_u: Mapped[float | None] = mapped_column(Float, nullable=True)
    tot_u: Mapped[float | None] = mapped_column(Float, nullable=True)
    graded: Mapped[int] = mapped_column(Integer, default=0)
    pk: Mapped[str | None] = mapped_column(Text, nullable=True)          # the prediction as it stood at the start (JSON)
    gr: Mapped[str | None] = mapped_column(Text, nullable=True)          # each market: [chance given, hit, price]
