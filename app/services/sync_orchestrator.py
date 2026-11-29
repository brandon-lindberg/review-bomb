"""
Sync orchestrator for OpenCritic data.

Features:
- Discovers releases independently of their catalog position
- Checkpoints catalog work when the request budget runs low
- Extracts critics/outlets from review responses to maximize data per request
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone, date
from decimal import Decimal
from typing import Optional, Dict, Any, List, Set

from sqlalchemy import select, func, and_, or_, case, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_maker
from app.models.models import (
    Game, Journalist, Outlet, Review, SyncState, SyncLog,
    SyncSource, SyncType, SyncStatus, OpenCriticMalformedGame,
)
from app.public_ids import generate_public_id
from app.services.opencritic import OpenCriticQuotaError, OpenCriticService
from app.services.score_normalizer import ScoreNormalizer
from app.services.game_matcher import GameMatcher
from app.services.game_taxonomy import (
    extract_opencritic_source_labels,
    sync_game_source_taxonomy,
)
from app.services.game_taxonomy_v2 import (
    apply_opencritic_description,
    refresh_game_taxonomy_v2_text,
)
from app.services.game_similarity_v3 import mark_game_similarity_v3_dirty
from app.services.steam import SteamService


class SyncOrchestrator:
    """Sync games and reviews within the OpenCritic request allowance."""

    GAMES_PER_REQUEST = 20  # OpenCritic RapidAPI currently returns max 20 per page
    DEFAULT_STALE_PAGES_BEFORE_STOP = 5  # For fast incremental tail-scan runs
    DEFAULT_TAIL_SCAN_PAGES = 60  # Always scan this many tail pages before stale-stop
    # Some OpenCritic games are created months before release, then receive
    # review metadata after our incremental tail scan has already moved past
    # their catalog position. Keep this wide enough to catch those backfills.
    RECENT_ID_RECON_WINDOW = 2500  # Reconcile /game/{id} for recent IDs missing from /game list
    RECENT_ID_MISS_RECHECK_HOURS = 24
    DISCOVERY_FEEDS = ("recently-released", "upcoming", "popular")
    CATALOG_GAP_BATCH_SIZE = 5
    SCHEDULED_CATALOG_GAP_CHECKS = 25
    SCHEDULED_UNRELEASED_RECHECK_LIMIT = 100
    SCHEDULED_UNRELEASED_RECHECK_HOURS = 48
    SCHEDULED_REVIEW_RECHECK_HOURS = 48
    SCHEDULED_UPCOMING_PRIORITY_DAYS = 14
    SCHEDULED_RELEASE_PRIORITY_DAYS = 7
    MATCH_NEW_GAME_GRACE_DAYS = 14  # Include newly added games even if release_date is old
    MATCH_STEAM_RETRY_DAYS = 7  # Retry window-only Steam misses (mostly console exclusives) weekly
    AUTO_REVIEW_REFRESH_DAYS = 45  # Rolling refresh window for existing games
    AUTO_REVIEW_REFRESH_LIMIT = None  # Refresh all games in the rolling window
    AUTO_REVIEW_REFRESH_MIN_HOURS = 6  # Skip games refreshed very recently
    # Critic reviews published within this many days of a claimed future launch
    # are treated as embargo coverage, not proof the game is already out.
    PRE_RELEASE_REVIEW_WINDOW_DAYS = 60

    # State keys for persistence
    STATE_SYNCED_GAMES = "synced_opencritic_game_ids"
    STATE_GAMES_QUEUE = "games_queue"
    STATE_LAST_GAME_SKIP = "last_game_skip"
    STATE_CATALOG_GAP_START = "opencritic_catalog_gap_start"
    STATE_RECENT_ID_MISSES = "opencritic_recent_id_misses"

    # Merged games: maps deprecated OpenCritic IDs to their canonical OpenCritic ID.
    # Reviews from deprecated games are redirected to the canonical game.
    # The deprecated game record is skipped during sync (not upserted).
    GAME_MERGES: Dict[int, int] = {
        # Overwatch 2 (OC 13288) merged back into Overwatch (OC 1673)
        # Blizzard dropped the "2" in Feb 2026, making OW2 just "Overwatch" again.
        13288: 1673,
    }

    def __init__(self, db: AsyncSession):
        self.db = db
        self.service = OpenCriticService()
        self._malformed_games_quarantined = 0

    @staticmethod
    def _should_replace_release_date(
        existing_release_date: Optional[date],
        candidate_release_date: Optional[date],
        today: Optional[date] = None,
        has_release_evidence: bool = True,
    ) -> bool:
        """
        Decide whether an incoming release date should replace the existing one.

        Guardrail: once a game has a known released date (<= today), do not allow
        OpenCritic to overwrite it with a future date, which can happen when the
        upstream API temporarily serves placeholder/fallback dates.

        The guardrail only holds when the game shows evidence of having shipped.
        A past date on a game with no user reviews and no established critic
        coverage is itself the placeholder: Marvel's Wolverine was ingested with
        OpenCritic's 2024-10-01 stand-in, and this rule then rejected its real
        2026-09-15 date on every sync from its February announcement onward.
        """
        if candidate_release_date is None:
            return False
        if existing_release_date is None:
            return True
        if candidate_release_date == existing_release_date:
            return False

        if today is None:
            today = datetime.now(timezone.utc).date()

        if existing_release_date <= today and candidate_release_date > today:
            return not has_release_evidence

        # For already-released dates, do not drift backward in time from
        # upstream placeholder/regression noise.
        if (
            existing_release_date <= today
            and candidate_release_date <= today
            and candidate_release_date < existing_release_date
        ):
            return False

        return True

    @staticmethod
    def _no_release_evidence_condition():
        """SQL condition for games with no sign of having shipped at all."""
        scored_review_exists = (
            select(Review.id)
            .where(
                Review.game_id == Game.id,
                Review.score_normalized.isnot(None),
            )
            .exists()
        )
        return and_(
            func.coalesce(Game.steam_sample_size, 0) == 0,
            Game.metacritic_user_score.is_(None),
            ~scored_review_exists,
        )

    async def _has_release_evidence(
        self,
        game: Any,
        candidate_release_date: date,
    ) -> bool:
        """
        Whether a game shows signs of having already shipped.

        User reviews only open at launch on both Steam and Metacritic, so either
        one is conclusive. Critic reviews are not: embargoes lift days before
        launch, so only coverage published well ahead of the claimed date counts.
        """
        if (game.steam_sample_size or 0) > 0:
            return True
        if game.metacritic_user_score is not None:
            return True

        established_coverage_cutoff = datetime.combine(
            candidate_release_date - timedelta(days=self.PRE_RELEASE_REVIEW_WINDOW_DAYS),
            datetime.min.time(),
            tzinfo=timezone.utc,
        )
        result = await self.db.execute(
            select(Review.id)
            .where(
                Review.game_id == game.id,
                Review.score_normalized.isnot(None),
                Review.published_at < established_coverage_cutoff,
            )
            .limit(1)
        )
        return result.first() is not None

    async def _should_apply_release_date(
        self,
        game: Any,
        candidate_release_date: Optional[date],
        today: date,
    ) -> bool:
        """Apply the release-date guard, looking up release evidence only when it decides."""
        existing_release_date = game.release_date
        has_release_evidence = True
        if (
            existing_release_date is not None
            and candidate_release_date is not None
            and existing_release_date <= today < candidate_release_date
        ):
            has_release_evidence = await self._has_release_evidence(
                game, candidate_release_date
            )
        return self._should_replace_release_date(
            existing_release_date,
            candidate_release_date,
            today=today,
            has_release_evidence=has_release_evidence,
        )

    @staticmethod
    def _opencritic_game_rejection_reason(game_data: Dict[str, Any]) -> Optional[str]:
        """Return why an upstream record is not safe to publish as a game."""
        if not game_data or not game_data.get("id"):
            return "missing_opencritic_id"

        name = str(game_data.get("name") or "").strip()
        if not name:
            return "missing_name"

        # OpenCritic occasionally exposes bad direct-ID records where the
        # "game" name is a review URL. Do not create public game pages for them.
        normalized_name = name.lower()
        if normalized_name.startswith(("http://", "https://")) or "://" in normalized_name:
            return "name_is_url"

        return None

    @classmethod
    def _is_valid_opencritic_game_data(cls, game_data: Dict[str, Any]) -> bool:
        """Reject malformed upstream records that are not real game entries."""
        return cls._opencritic_game_rejection_reason(game_data) is None

    async def _get_state(self, key: str, default: str = "") -> str:
        """Get a sync state value."""
        result = await self.db.execute(
            select(SyncState.value).where(SyncState.key == key)
        )
        value = result.scalar_one_or_none()
        return value if value is not None else default

    async def _set_state(self, key: str, value: str) -> None:
        """Set a sync state value."""
        stmt = insert(SyncState).values(key=key, value=value)
        stmt = stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={"value": stmt.excluded.value, "updated_at": datetime.now(timezone.utc)},
        )
        await self.db.execute(stmt)
        await self.db.commit()

    async def _get_synced_game_ids(self) -> Set[int]:
        """Get set of already-synced OpenCritic game IDs."""
        data = await self._get_state(self.STATE_SYNCED_GAMES, "[]")
        return set(json.loads(data))

    async def _add_synced_game_id(self, game_id: int) -> None:
        """Mark a game as synced."""
        synced = await self._get_synced_game_ids()
        synced.add(game_id)
        await self._set_state(self.STATE_SYNCED_GAMES, json.dumps(list(synced)))

    async def _get_games_queue(self) -> List[Dict[str, Any]]:
        """Get queue of games waiting to be synced."""
        data = await self._get_state(self.STATE_GAMES_QUEUE, "[]")
        return json.loads(data)

    async def _set_games_queue(self, queue: List[Dict[str, Any]]) -> None:
        """Update the games queue."""
        await self._set_state(self.STATE_GAMES_QUEUE, json.dumps(queue))

    async def _quarantine_malformed_opencritic_game(
        self,
        game_data: Dict[str, Any],
        reason: str,
    ) -> None:
        """Store malformed OpenCritic game data without publishing a game row."""
        opencritic_id = game_data.get("id") if game_data else None
        if opencritic_id is None:
            return

        try:
            opencritic_id = int(opencritic_id)
        except (TypeError, ValueError):
            return

        now = datetime.now(timezone.utc)
        stmt = insert(OpenCriticMalformedGame).values(
            opencritic_id=opencritic_id,
            name=game_data.get("name"),
            source_url=game_data.get("url"),
            reason=reason,
            raw_payload=game_data,
            seen_count=1,
            first_seen_at=now,
            last_seen_at=now,
            resolved_at=None,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["opencritic_id"],
            set_={
                "name": stmt.excluded.name,
                "source_url": stmt.excluded.source_url,
                "reason": stmt.excluded.reason,
                "raw_payload": stmt.excluded.raw_payload,
                "seen_count": OpenCriticMalformedGame.seen_count + 1,
                "last_seen_at": now,
                "resolved_at": None,
            },
        )
        await self.db.execute(stmt)
        self._malformed_games_quarantined += 1

    async def _fetch_game_batch(self, skip: int = 0) -> tuple[List[Dict[str, Any]], int]:
        """
        Fetch a batch of games from OpenCritic.

        Returns:
            Tuple of (games_list, api_count).
            api_count is the number of raw records returned by OpenCritic.
        """
        print(f"Fetching games batch (skip={skip})...")
        games = await self.service.get_games(skip=skip, limit=self.GAMES_PER_REQUEST, sort="date")

        if not games:
            return [], 0

        # Do not filter game list here: we want to ingest newly created titles
        # even if OpenCritic has not populated release/review metadata yet.
        return games, len(games)

    async def _upsert_outlet_from_review(self, outlet_data: Dict[str, Any]) -> Optional[int]:
        """Insert/update outlet from review data and return internal ID."""
        if not outlet_data or not outlet_data.get("id"):
            return None

        transformed = OpenCriticService.transform_outlet(outlet_data)
        stmt = insert(Outlet).values(public_id=generate_public_id(), **transformed)
        stmt = stmt.on_conflict_do_update(
            index_elements=["opencritic_id"],
            set_={
                "name": stmt.excluded.name,
                "website_url": stmt.excluded.website_url,
                "logo_url": stmt.excluded.logo_url,
                "updated_at": datetime.now(timezone.utc),
            },
        )
        await self.db.execute(stmt)

        # Get the ID
        result = await self.db.execute(
            select(Outlet.id).where(Outlet.opencritic_id == transformed["opencritic_id"])
        )
        return result.scalar_one_or_none()

    async def _upsert_journalist_from_review(self, author_data: Dict[str, Any]) -> Optional[int]:
        """Insert/update journalist from review author data and return internal ID."""
        if not author_data or not author_data.get("id"):
            return None

        transformed = OpenCriticService.transform_critic(author_data)
        stmt = insert(Journalist).values(public_id=generate_public_id(), **transformed)
        stmt = stmt.on_conflict_do_update(
            index_elements=["opencritic_id"],
            set_={
                "name": stmt.excluded.name,
                "image_url": stmt.excluded.image_url,
                "updated_at": datetime.now(timezone.utc),
            },
        )
        await self.db.execute(stmt)

        # Get the ID
        result = await self.db.execute(
            select(Journalist.id).where(Journalist.opencritic_id == transformed["opencritic_id"])
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _outlet_staff_opencritic_id(outlet_opencritic_id: int) -> int:
        """
        Build a deterministic synthetic OpenCritic critic ID for outlet-staff fallbacks.

        OpenCritic critic IDs are positive integers; we reserve a distant negative range
        for generated "Outlet Staff" pseudo-critics so reviews without author data can
        still be ingested and associated with a stable journalist row.
        """
        return -(1_000_000_000 + int(outlet_opencritic_id))

    async def _upsert_outlet_staff_journalist(
        self,
        outlet_data: Dict[str, Any],
    ) -> Optional[int]:
        """
        Upsert a deterministic pseudo-journalist for reviews that have no author.

        This preserves scored reviews where OpenCritic omits Authors while still
        satisfying our non-null Review.journalist_id constraint.
        """
        if not outlet_data:
            return None

        outlet_opencritic_id = outlet_data.get("id")
        outlet_name = (outlet_data.get("name") or "").strip() or "Unknown Outlet"
        pseudo_name = f"{outlet_name} Staff"

        synthetic_oc_id = None
        if outlet_opencritic_id is not None:
            try:
                synthetic_oc_id = self._outlet_staff_opencritic_id(int(outlet_opencritic_id))
            except (TypeError, ValueError):
                synthetic_oc_id = None

        if synthetic_oc_id is not None:
            stmt = insert(Journalist).values(
                public_id=generate_public_id(),
                name=pseudo_name,
                opencritic_id=synthetic_oc_id,
                image_url=None,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["opencritic_id"],
                set_={
                    "name": stmt.excluded.name,
                    "updated_at": datetime.now(timezone.utc),
                },
            )
            await self.db.execute(stmt)
            result = await self.db.execute(
                select(Journalist.id).where(Journalist.opencritic_id == synthetic_oc_id)
            )
            return result.scalar_one_or_none()

        # Last-resort fallback when outlet has no numeric OpenCritic ID.
        result = await self.db.execute(
            select(Journalist.id).where(
                Journalist.opencritic_id.is_(None),
                Journalist.name == pseudo_name,
            ).limit(1)
        )
        existing_id = result.scalar_one_or_none()
        if existing_id:
            return existing_id

        stmt = insert(Journalist).values(
            public_id=generate_public_id(),
            name=pseudo_name,
            opencritic_id=None,
            image_url=None,
        )
        await self.db.execute(stmt)
        result = await self.db.execute(
            select(Journalist.id).where(
                Journalist.opencritic_id.is_(None),
                Journalist.name == pseudo_name,
            ).order_by(Journalist.id.desc()).limit(1)
        )
        return result.scalars().first()

    async def _upsert_game(self, game_data: Dict[str, Any]) -> Optional[int]:
        """Insert/update game and return internal ID."""
        rejection_reason = self._opencritic_game_rejection_reason(game_data)
        if rejection_reason:
            await self._quarantine_malformed_opencritic_game(
                game_data,
                rejection_reason,
            )
            print(
                "Quarantined malformed OpenCritic game payload "
                f"(OC ID: {game_data.get('id') if game_data else None}, "
                f"reason: {rejection_reason}, "
                f"name: {game_data.get('name') if game_data else None})"
            )
            return None

        await self.db.execute(
            update(OpenCriticMalformedGame)
            .where(
                OpenCriticMalformedGame.opencritic_id == game_data.get("id"),
                OpenCriticMalformedGame.resolved_at.is_(None),
            )
            .values(resolved_at=datetime.now(timezone.utc))
        )

        transformed = OpenCriticService.transform_game(game_data)
        stmt = insert(Game).values(public_id=generate_public_id(), **transformed)
        today = datetime.now(timezone.utc).date()

        # Decide the conflict-path release date with the same guard every other
        # sync path uses. Columns only: loading the Game entity here would put a
        # pre-upsert copy in the identity map for the lookup below.
        existing_result = await self.db.execute(
            select(
                Game.id,
                Game.release_date,
                Game.steam_sample_size,
                Game.metacritic_user_score,
            ).where(Game.opencritic_id == transformed["opencritic_id"])
        )
        existing = existing_result.first()
        keep_existing_release_date = existing is not None and not (
            await self._should_apply_release_date(
                existing,
                transformed["release_date"],
                today,
            )
        )

        stmt = stmt.on_conflict_do_update(
            index_elements=["opencritic_id"],
            set_={
                "title": stmt.excluded.title,
                "description": stmt.excluded.description,
                "opencritic_description": stmt.excluded.opencritic_description,
                # Keep existing date when OpenCritic omits it temporarily, and
                # when the guard rejects the incoming one.
                "release_date": (
                    Game.release_date
                    if keep_existing_release_date
                    else stmt.excluded.release_date
                ),
                "top_critic_score": stmt.excluded.top_critic_score,
                "percent_recommended": stmt.excluded.percent_recommended,
                "tier": stmt.excluded.tier,
                "image_url": stmt.excluded.image_url,
                "updated_at": datetime.now(timezone.utc),
            },
        )
        await self.db.execute(stmt)

        # Get the ID
        result = await self.db.execute(
            select(Game).where(Game.opencritic_id == transformed["opencritic_id"])
        )
        game = result.scalar_one_or_none()
        if game is not None:
            await sync_game_source_taxonomy(
                self.db,
                game,
                source="opencritic",
                source_labels=extract_opencritic_source_labels(game_data),
            )
            return game.id
        return None

    async def _sync_game_reviews(
        self, opencritic_game_id: int, internal_game_id: int, *, strict: bool = False
    ) -> int:
        """
        Fetch and sync all reviews for a game.

        Also extracts and upserts critics/outlets from the review data.

        Returns number of reviews synced.
        """
        reviews = await self.service.get_game_reviews(
            opencritic_game_id, **({"strict": True} if strict else {})
        )
        synced_count = 0
        # Track journalist/outlet published_at for last_review_at updates
        journalist_latest: Dict[int, datetime] = {}
        outlet_latest: Dict[int, datetime] = {}

        for review_data in reviews:
            try:
                # Extract and upsert outlet from review
                outlet_data = review_data.get("Outlet", {})
                outlet_id = await self._upsert_outlet_from_review(outlet_data)

                # Extract and upsert author (journalist) from review
                authors = review_data.get("Authors", [])
                journalist_id = None
                if authors:
                    journalist_id = await self._upsert_journalist_from_review(authors[0])

                # OpenCritic sometimes emits valid scored reviews without Authors.
                # Preserve these via a stable per-outlet pseudo-journalist.
                if not journalist_id:
                    journalist_id = await self._upsert_outlet_staff_journalist(outlet_data)

                if not journalist_id:
                    continue

                # Transform and insert review
                transformed = OpenCriticService.transform_review(review_data)

                # Skip reviews without valid scores
                if transformed["score_normalized"] is None:
                    continue

                review_values = {
                    "journalist_id": journalist_id,
                    "game_id": internal_game_id,
                    "outlet_id": outlet_id,
                    "score_raw": transformed["score_raw"],
                    "score_scale": transformed["score_scale"],
                    "score_normalized": transformed["score_normalized"],
                    "review_url": transformed["review_url"],
                    "snippet": transformed["snippet"],
                    "published_at": transformed["published_at"],
                    "opencritic_review_id": transformed["opencritic_review_id"],
                }

                stmt = insert(Review).values(**review_values)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["opencritic_review_id"],
                    set_={
                        "journalist_id": stmt.excluded.journalist_id,
                        "game_id": stmt.excluded.game_id,
                        "outlet_id": stmt.excluded.outlet_id,
                        "score_raw": stmt.excluded.score_raw,
                        "score_scale": stmt.excluded.score_scale,
                        "score_normalized": stmt.excluded.score_normalized,
                        "review_url": stmt.excluded.review_url,
                        "snippet": stmt.excluded.snippet,
                        "published_at": stmt.excluded.published_at,
                        "updated_at": datetime.now(timezone.utc),
                    },
                )
                await self.db.execute(stmt)
                synced_count += 1

                # Track latest published_at per journalist/outlet
                # Guard against obviously wrong future dates from OpenCritic
                pub_at = transformed.get("published_at")
                max_reasonable_date = datetime.now(timezone.utc) + timedelta(days=30)
                if pub_at and pub_at <= max_reasonable_date:
                    if journalist_id not in journalist_latest or pub_at > journalist_latest[journalist_id]:
                        journalist_latest[journalist_id] = pub_at
                    if outlet_id and (outlet_id not in outlet_latest or pub_at > outlet_latest[outlet_id]):
                        outlet_latest[outlet_id] = pub_at
                elif pub_at and pub_at > max_reasonable_date:
                    print(f"Warning: Skipping future date {pub_at} for review {transformed.get('opencritic_review_id')}")

            except Exception as e:
                if strict:
                    raise
                print(f"Error processing review: {e}")
                continue

        # Update last_review_at on journalists and outlets
        for j_id, latest in journalist_latest.items():
            j_obj = await self.db.get(Journalist, j_id)
            if j_obj and (j_obj.last_review_at is None or latest > j_obj.last_review_at):
                j_obj.last_review_at = latest

        for o_id, latest in outlet_latest.items():
            o_obj = await self.db.get(Outlet, o_id)
            if o_obj and (o_obj.last_review_at is None or latest > o_obj.last_review_at):
                o_obj.last_review_at = latest

        if not strict:
            await self.db.commit()
        return synced_count

    async def _update_game_critic_aggregates(self, internal_game_id: int) -> None:
        """
        Recompute denormalized critic aggregates for a game from Review rows.

        This keeps avg_critic_score and critic_review_count current during sync,
        so a separate backfill is not required for newly synced games.
        """
        result = await self.db.execute(
            select(
                func.avg(Review.score_normalized),
                func.count(Review.id),
            ).where(
                Review.game_id == internal_game_id,
                Review.score_normalized.isnot(None),
            )
        )
        avg_score_raw, review_count = result.first() or (None, 0)

        game_obj = await self.db.get(Game, internal_game_id)
        if not game_obj:
            return

        if review_count and avg_score_raw is not None:
            game_obj.avg_critic_score = Decimal(str(round(float(avg_score_raw), 2)))
            game_obj.critic_review_count = int(review_count)
        else:
            game_obj.avg_critic_score = None
            game_obj.critic_review_count = 0

    async def _import_opencritic_game(self, game_data: Dict[str, Any]) -> Optional[int]:
        """Ingest a game, its source identifiers, and reviews in one transaction."""
        internal_id = await self._upsert_game(game_data)
        if internal_id is None:
            await self.db.commit()  # Persist the malformed payload for diagnosis.
            return None

        opencritic_id = game_data["id"]
        game = await self.db.get(Game, internal_id)
        if not game.metacritic_slug:
            game.metacritic_slug = GameMatcher.find_metacritic_slug(game.title, opencritic_id)
            mark_game_similarity_v3_dirty(game, "source_identifier_metacritic")
        reviews = await self._sync_game_reviews(opencritic_id, internal_id, strict=True)
        await self._update_game_critic_aggregates(internal_id)
        game.last_review_sync_at = datetime.now(timezone.utc)
        await self.db.commit()
        print(f"Imported {game.title} (OC ID: {opencritic_id}, {reviews} scored reviews)")
        return reviews

    async def _get_discovery_game(self, opencritic_id: int) -> Optional[Dict[str, Any]]:
        game_data = await self.service.get_game(
            opencritic_id, quiet_missing=True, strict=True, max_retries=6
        )
        if game_data is not None and (
            not isinstance(game_data, dict) or game_data.get("id") != opencritic_id
        ):
            raise RuntimeError(f"OpenCritic returned the wrong game for ID {opencritic_id}")
        return game_data

    async def _discover_release_games(self) -> Dict[str, int]:
        """Find releases even when their OpenCritic ID is years old."""
        candidate_ids: dict[int, None] = {}
        scored_ids = set()
        for feed in self.DISCOVERY_FEEDS:
            rows = await self.service.get_release_feed(feed)
            for game in rows:
                if not self._is_valid_opencritic_game_data(game) or game["id"] in self.GAME_MERGES:
                    continue
                candidate_ids.setdefault(game["id"], None)
                score = game.get("topCriticScore")
                if isinstance(score, (int, float)) and score >= 0:
                    scored_ids.add(game["id"])
        present = {
            game.opencritic_id: game for game in await self.db.scalars(
                select(Game).where(Game.opencritic_id.in_(candidate_ids))
            )
        }
        missing_ids = [opencritic_id for opencritic_id in candidate_ids if opencritic_id not in present]
        print(f"OpenCritic discovery feeds: {len(candidate_ids)} titles, {len(missing_ids)} missing")
        stats = {"games_synced": 0, "reviews_synced": 0}
        for opencritic_id in missing_ids:
            data = await self._get_discovery_game(opencritic_id)
            if data is None:
                raise RuntimeError(f"OpenCritic discovery feed game {opencritic_id} has no details")
            reviews = await self._import_opencritic_game(data)
            if reviews is not None:
                stats["games_synced"] += 1
                stats["reviews_synced"] += reviews
        stale_cutoff = datetime.now(timezone.utc) - timedelta(hours=self.AUTO_REVIEW_REFRESH_MIN_HOURS)
        missing_reviews = [
            present[opencritic_id] for opencritic_id in candidate_ids
            if opencritic_id in scored_ids and opencritic_id in present
            and not present[opencritic_id].critic_review_count
            and (
                present[opencritic_id].last_review_sync_at is None
                or present[opencritic_id].last_review_sync_at < stale_cutoff
            )
        ]
        if missing_reviews:
            refresh_stats = await self._refresh_games_reviews(missing_reviews)
            stats["reviews_synced"] += refresh_stats["reviews_synced"]
        return stats

    async def audit_catalog_gaps(
        self, start_id: Optional[int] = None, *, limit: Optional[int] = None
    ) -> Dict[str, int]:
        """Check untracked IDs and save where to resume the sweep."""
        if start_id is None:
            start_id = int(await self._get_state(self.STATE_CATALOG_GAP_START, "1"))
        next_id = start_id
        stats = {"ids_checked": 0, "games_synced": 0, "reviews_synced": 0, "malformed": 0}
        try:
            known_ids = set(await self.db.scalars(
                select(Game.opencritic_id).where(Game.opencritic_id > 0)
            ))
            if not known_ids:
                raise RuntimeError("Seed the OpenCritic catalog before checking for ID gaps")
            highest_id = max(known_ids)
            missing_ids = sorted(
                set(range(start_id, highest_id + 1)) - known_ids - self.GAME_MERGES.keys()
            )
            selected_ids = missing_ids[:limit]
            print(
                f"Auditing {len(selected_ids)} of {len(missing_ids)} untracked OpenCritic IDs between "
                f"{start_id} and {highest_id}"
            )
            for start in range(0, len(selected_ids), self.CATALOG_GAP_BATCH_SIZE):
                batch = selected_ids[start:start + self.CATALOG_GAP_BATCH_SIZE]
                results = await asyncio.gather(
                    *(self._get_discovery_game(opencritic_id) for opencritic_id in batch),
                    return_exceptions=True,
                )
                for opencritic_id, data in zip(batch, results):
                    next_id = opencritic_id
                    if isinstance(data, BaseException):
                        raise data
                    if data is not None:
                        reviews = await self._import_opencritic_game(data)
                        if reviews is None:
                            stats["malformed"] += 1
                        else:
                            stats["games_synced"] += 1
                            stats["reviews_synced"] += reviews
                    stats["ids_checked"] += 1
                    next_id = opencritic_id + 1
            if len(selected_ids) == len(missing_ids):
                next_id = 1
            return stats
        except OpenCriticQuotaError as exc:
            await self.db.rollback()
            print(f"{exc} Catalog audit will resume at OpenCritic ID {next_id}.")
            return stats
        except Exception:
            await self.db.rollback()
            raise
        finally:
            await self._set_state(self.STATE_CATALOG_GAP_START, str(next_id))

    async def _reconcile_recent_id_window(self, synced_ids: Set[int]) -> Dict[str, int]:
        """
        Reconcile recent OpenCritic IDs via direct /game/{id} calls.

        OpenCritic's paginated /game listing can omit some titles even though
        /game/{id} and search endpoints return them. This catches those gaps.
        """
        if not synced_ids:
            return {"discovered": 0, "games_synced": 0, "reviews_synced": 0}

        max_seen_id = max(synced_ids)
        start_id = max(1, max_seen_id - self.RECENT_ID_RECON_WINDOW)
        nearby_games = await self.db.scalars(
            select(Game.opencritic_id).where(Game.opencritic_id.between(start_id, max_seen_id))
        )
        known_ids = synced_ids.union(nearby_games)
        now = datetime.now(timezone.utc)
        expires_before = (now - timedelta(hours=self.RECENT_ID_MISS_RECHECK_HOURS)).timestamp()
        previous_misses = json.loads(await self._get_state(self.STATE_RECENT_ID_MISSES, "{}"))
        recent_misses = {
            game_id: checked_at for game_id, checked_at in previous_misses.items()
            if checked_at > expires_before and start_id <= int(game_id) <= max_seen_id
            and int(game_id) not in known_ids
        }
        print(
            f"Reconciling direct OpenCritic IDs {start_id}-{max_seen_id} "
            f"for out-of-list games ({len(recent_misses)} recent misses skipped)..."
        )

        stats = {
            "discovered": 0,
            "games_synced": 0,
            "reviews_synced": 0,
        }

        for opencritic_game_id in range(start_id, max_seen_id + 1):
            if opencritic_game_id in known_ids or str(opencritic_game_id) in recent_misses:
                continue

            game_data = await self._get_discovery_game(opencritic_game_id)
            if game_data is None:
                recent_misses[str(opencritic_game_id)] = now.timestamp()
                continue

            stats["discovered"] += 1
            print(
                f"Discovered out-of-list game: {game_data.get('name')} "
                f"(OC ID: {opencritic_game_id})"
            )

            # Handle deprecated merged IDs the same way as the main sync loop.
            if opencritic_game_id in self.GAME_MERGES:
                canonical_oc_id = self.GAME_MERGES[opencritic_game_id]
                canonical_result = await self.db.execute(
                    select(Game.id).where(Game.opencritic_id == canonical_oc_id)
                )
                canonical_game_id = canonical_result.scalar_one_or_none()
                if canonical_game_id:
                    reviews_synced = await self._sync_game_reviews(
                        opencritic_game_id, canonical_game_id
                    )
                    await self._update_game_critic_aggregates(canonical_game_id)
                    await self._add_synced_game_id(opencritic_game_id)
                    synced_ids.add(opencritic_game_id)
                    stats["reviews_synced"] += reviews_synced
                    print(f"  Redirected {reviews_synced} reviews to canonical game")
                    continue

            internal_game_id = await self._upsert_game(game_data)
            if not internal_game_id:
                continue

            reviews_synced = await self._sync_game_reviews(
                opencritic_game_id, internal_game_id
            )
            await self._update_game_critic_aggregates(internal_game_id)

            game_obj = await self.db.get(Game, internal_game_id)
            if game_obj:
                game_obj.last_review_sync_at = datetime.now(timezone.utc)

            await self._add_synced_game_id(opencritic_game_id)
            synced_ids.add(opencritic_game_id)

            stats["games_synced"] += 1
            stats["reviews_synced"] += reviews_synced
            print(f"  Synced {reviews_synced} reviews")

        if recent_misses != previous_misses:
            await self._set_state(self.STATE_RECENT_ID_MISSES, json.dumps(recent_misses))
        return stats

    async def _refresh_recent_unreleased_games(
        self, synced_ids: Set[int], *, scheduled: bool = False,
        review_days: int = AUTO_REVIEW_REFRESH_DAYS,
    ) -> Dict[str, int]:
        """
        Recheck all games with unknown/future release dates.

        Some titles are discovered pre-release (or with missing release date),
        then later get metadata corrections. Refresh them explicitly so release
        dates are corrected as titles ship.

        Past-dated games with no sign of having shipped are rechecked too. A
        placeholder date that has already passed otherwise drops the game out of
        every sync path: the tail scan skips known IDs and the review refresh
        only looks at recent release dates.
        """
        stats = {
            "games_checked": 0,
            "games_updated": 0,
            "release_dates_updated": 0,
            "reviews_synced": 0,
        }
        if not synced_ids:
            return stats

        now = datetime.now(timezone.utc)
        today = now.date()
        review_cutoff = today - timedelta(days=review_days)

        query = select(Game).where(
            Game.opencritic_id.isnot(None),
            or_(
                Game.release_date.is_(None),
                Game.release_date > today,
                self._no_release_evidence_condition(),
            ),
        )
        if scheduled:
            cutoff = now - timedelta(hours=self.SCHEDULED_UNRELEASED_RECHECK_HOURS)
            query = query.where(
                or_(Game.release_date.is_(None), Game.release_date < review_cutoff),
                or_(Game.last_review_sync_at.is_(None), Game.last_review_sync_at < cutoff)
            ).order_by(Game.last_review_sync_at.asc().nulls_first()).limit(
                self.SCHEDULED_UNRELEASED_RECHECK_LIMIT
            )
        candidates_result = await self.db.execute(
            query.order_by(
                Game.release_date.asc().nulls_first(),
                Game.opencritic_id.desc().nulls_last(),
                Game.id.desc(),
            )
        )
        candidates = candidates_result.scalars().all()
        if not candidates:
            return stats

        print(
            f"Refreshing {len(candidates)} games with unknown/future "
            "release dates or no release evidence..."
        )

        for game in candidates:
            opencritic_game_id = game.opencritic_id
            if not opencritic_game_id:
                continue

            stats["games_checked"] += 1
            old_release_date = game.release_date
            metadata_updated = False

            if scheduled:
                game_data = await self._get_discovery_game(opencritic_game_id)
                if game_data is None:
                    continue
            else:
                game_data = await self.service.get_game(opencritic_game_id)
            if game_data:
                transformed = OpenCriticService.transform_game(game_data)
                await sync_game_source_taxonomy(
                    self.db,
                    game,
                    source="opencritic",
                    source_labels=extract_opencritic_source_labels(game_data),
                )

                if transformed.get("title") and transformed["title"] != game.title:
                    game.title = transformed["title"]
                    metadata_updated = True
                    mark_game_similarity_v3_dirty(game, "game_title")

                if (
                    transformed.get("description") is not None
                    and transformed["description"] != game.description
                ):
                    game.description = transformed["description"]
                    metadata_updated = True
                if apply_opencritic_description(game, transformed.get("description")):
                    refresh_game_taxonomy_v2_text(game)
                    metadata_updated = True
                    mark_game_similarity_v3_dirty(game, "source_text_opencritic")

                new_release_date = transformed.get("release_date")
                if await self._should_apply_release_date(
                    game,
                    new_release_date,
                    today,
                ):
                    game.release_date = new_release_date
                    metadata_updated = True
                    stats["release_dates_updated"] += 1

                for field in (
                    "top_critic_score",
                    "percent_recommended",
                    "tier",
                    "image_url",
                ):
                    new_value = transformed.get(field)
                    if new_value is not None and new_value != getattr(game, field):
                        setattr(game, field, new_value)
                        metadata_updated = True

            reviews_synced = 0
            needs_reviews = not scheduled or (
                game.release_date is not None and game.release_date >= review_cutoff
                and (game_data.get("numReviews") != 0 or game.critic_review_count)
            )
            if needs_reviews:
                reviews_synced = await self._sync_game_reviews(
                    opencritic_game_id, game.id, strict=scheduled
                )
                await self._update_game_critic_aggregates(game.id)
            stats["reviews_synced"] += reviews_synced

            if scheduled or reviews_synced > 0:
                game.last_review_sync_at = datetime.now(timezone.utc)

            if metadata_updated:
                stats["games_updated"] += 1
                if old_release_date != game.release_date:
                    print(
                        f"  Release date updated: {game.title} "
                        f"({old_release_date} -> {game.release_date})"
                    )

            await self.db.commit()

        return stats

    async def run_daily_sync(
        self,
        continuous: bool = True,
        full_scan: bool = False,
        stale_pages_before_stop: int = DEFAULT_STALE_PAGES_BEFORE_STOP,
        auto_refresh_recent_reviews: bool = True,
        review_refresh_days: int = AUTO_REVIEW_REFRESH_DAYS,
        review_refresh_limit: Optional[int] = AUTO_REVIEW_REFRESH_LIMIT,
        review_refresh_min_hours: int = AUTO_REVIEW_REFRESH_MIN_HOURS,
        request_budget: Optional[int] = None,
        scheduled: bool = False,
    ) -> Dict[str, Any]:
        """
        Run the sync.

        Args:
            continuous: If True, keep fetching until all games are synced.
                       If False, only fetch one batch.
            full_scan: If True, always traverse the full OpenCritic catalog.
            stale_pages_before_stop: In incremental mode, stop after this many
                consecutive pages contain no unsynced game IDs. Set to 0 to disable.
            auto_refresh_recent_reviews: If True, also refresh recent existing games
                so new critic reviews are captured after initial game ingest.
            review_refresh_days: Release/created window used for auto refresh.
            review_refresh_limit: Max games to refresh automatically per run.
            review_refresh_min_hours: Skip games refreshed within this many hours.
            request_budget: Maximum HTTP attempts before deferring work to another run.
            scheduled: Prioritize launch coverage and respect the live provider quota.

        Returns stats about what was synced.
        """
        scheduled = scheduled or request_budget is not None
        self.service.request_budget = request_budget
        self.service.use_provider_quota = scheduled
        tail_scan_mode = continuous and not full_scan
        use_stale_stop = tail_scan_mode and stale_pages_before_stop > 0
        print(
            "Starting sync "
            f"(continuous={continuous}, full_scan={full_scan}, "
            f"stale_pages_before_stop={stale_pages_before_stop}, "
            f"auto_refresh_recent_reviews={auto_refresh_recent_reviews})"
        )

        # Create sync log
        sync_log = SyncLog(
            source=SyncSource.OPENCRITIC,
            sync_type=SyncType.FULL if continuous else SyncType.INCREMENTAL,
            status=SyncStatus.RUNNING,
        )
        self.db.add(sync_log)
        await self.db.commit()
        await self.db.refresh(sync_log)

        stats = {
            "games_synced": 0,
            "reviews_synced": 0,
            "id_reconcile_discovered": 0,
            "release_feed_discovered": 0,
            "release_dates_updated": 0,
            "unreleased_games_rechecked": 0,
            "recent_reviews_refreshed_games": 0,
            "recent_reviews_refreshed_reviews": 0,
            "recent_reviews_refresh_failed": 0,
            "malformed_games_quarantined": 0,
            "journalists_discovered": 0,
            "outlets_discovered": 0,
            "requests_used": 0,
        }
        games_queue = None
        pending_game = None
        phase = "release feed discovery"

        try:
            # Count existing entities for stats
            journalists_before = await self.db.execute(select(func.count()).select_from(Journalist))
            outlets_before = await self.db.execute(select(func.count()).select_from(Outlet))
            journalists_count_before = journalists_before.scalar() or 0
            outlets_count_before = outlets_before.scalar() or 0

            synced_ids = await self._get_synced_game_ids()
            if continuous:
                discovery = await self._discover_release_games()
                stats["release_feed_discovered"] = discovery["games_synced"]
                stats["games_synced"] += discovery["games_synced"]
                stats["reviews_synced"] += discovery["reviews_synced"]
                if auto_refresh_recent_reviews:
                    phase = "launch and recent review refresh"
                    recent_games = await self._get_recent_review_refresh_games(
                        days=review_refresh_days,
                        limit=review_refresh_limit,
                        all_games=False,
                        min_hours_since_last_sync=review_refresh_min_hours,
                        scheduled=scheduled,
                    )
                    print(
                        "Auto-refreshing reviews for "
                        f"{len(recent_games)} games due in the {review_refresh_days}-day release window "
                        "and upcoming releases."
                    )
                    refresh_stats = await self._refresh_games_reviews(
                        recent_games, strict=scheduled, skip_empty_review_feeds=scheduled
                    )
                    stats["recent_reviews_refreshed_games"] += refresh_stats["games_refreshed"]
                    stats["recent_reviews_refreshed_reviews"] += refresh_stats["reviews_synced"]
                    stats["recent_reviews_refresh_failed"] += refresh_stats["games_failed"]
                    stats["reviews_synced"] += refresh_stats["reviews_synced"]
            phase = "incremental catalog discovery"
            games_queue = await self._get_games_queue()
            all_games_fetched = False
            last_skip = int(await self._get_state(self.STATE_LAST_GAME_SKIP, "0"))
            stale_pages_seen = 0
            pages_fetched = 0
            min_pages_before_stale = 0

            # OpenCritic `sort=date` is oldest-first, so new games appear near
            # the end of pagination. Non-full scans start near the tail.
            if tail_scan_mode:
                estimated_total = max(last_skip, len(synced_ids))
                backtrack_pages = max(
                    self.DEFAULT_TAIL_SCAN_PAGES,
                    stale_pages_before_stop,
                )
                next_skip = max(0, estimated_total - (backtrack_pages * self.GAMES_PER_REQUEST))
                min_pages_before_stale = backtrack_pages if use_stale_stop else 0
                print(
                    f"Scanning near catalog tail (start skip={next_skip}, "
                    f"estimated total={estimated_total}, tail pages={backtrack_pages})"
                )
            else:
                next_skip = 0
                if continuous and full_scan:
                    print("Running full catalog scan from skip=0.")

            # Main sync loop - keeps running until all games are fetched and processed
            while not all_games_fetched:
                # If queue is empty, fetch more games
                if not games_queue:
                    pending_game = None
                    # Fetch a batch of games
                    batch, api_count = await self._fetch_game_batch(skip=next_skip)
                    pages_fetched += 1

                    if api_count == 0:
                        # End of list for current scan.
                        all_games_fetched = True
                        print("All games fetched from API")
                        break

                    # Filter out already-synced games
                    games_queue = [
                        g for g in batch
                        if g.get("id") and g["id"] not in synced_ids
                    ]
                    new_games_in_batch = len(games_queue)

                    next_skip += api_count
                    await self._set_state(self.STATE_LAST_GAME_SKIP, str(next_skip))

                    if games_queue:
                        print(
                            f"Fetched {api_count} games, {new_games_in_batch} new to sync "
                            f"(skip={next_skip - api_count})"
                        )
                    elif use_stale_stop:
                        if pages_fetched >= min_pages_before_stale:
                            stale_pages_seen += 1
                            print(
                                f"Fetched {api_count} games, 0 new to sync "
                                f"(stale page {stale_pages_seen}/{stale_pages_before_stop})"
                            )
                            if stale_pages_seen >= stale_pages_before_stop:
                                all_games_fetched = True
                                print(
                                    "Stopping early after consecutive stale pages; "
                                    "run with --full-scan for a complete sweep."
                                )
                                break
                        else:
                            print(
                                f"Fetched {api_count} games, 0 new to sync "
                                f"(warming tail window {pages_fetched}/{min_pages_before_stale})"
                            )
                    else:
                        print(
                            f"Fetched {api_count} games, 0 new to sync "
                            f"(skip={next_skip - api_count})"
                        )

                    if new_games_in_batch > 0:
                        stale_pages_seen = 0

                    # In non-continuous mode, only fetch once
                    if not continuous and not games_queue:
                        break

                # Process games from queue
                while games_queue:
                    game_data = games_queue.pop(0)
                    pending_game = game_data
                    opencritic_game_id = game_data.get("id")

                    if not opencritic_game_id or opencritic_game_id in synced_ids:
                        continue

                    # Check if this game has been merged into another
                    if opencritic_game_id in self.GAME_MERGES:
                        canonical_oc_id = self.GAME_MERGES[opencritic_game_id]
                        # Find canonical game's internal ID
                        canonical_result = await self.db.execute(
                            select(Game.id).where(Game.opencritic_id == canonical_oc_id)
                        )
                        canonical_game_id = canonical_result.scalar_one_or_none()
                        if canonical_game_id:
                            print(f"Redirecting merged game: {game_data.get('name')} (OC {opencritic_game_id}) -> canonical OC {canonical_oc_id}")
                            # Fetch reviews from the deprecated OC entry and attach to canonical game
                            reviews_synced = await self._sync_game_reviews(opencritic_game_id, canonical_game_id)
                            await self._update_game_critic_aggregates(canonical_game_id)
                            await self._add_synced_game_id(opencritic_game_id)
                            synced_ids.add(opencritic_game_id)
                            stats["reviews_synced"] += reviews_synced
                            print(f"  Redirected {reviews_synced} reviews to canonical game")
                            continue
                        else:
                            print(f"Warning: canonical game OC {canonical_oc_id} not found, syncing normally")

                    print(f"Syncing game: {game_data.get('name')} (OC ID: {opencritic_game_id})")

                    # Upsert game
                    internal_game_id = await self._upsert_game(game_data)
                    if not internal_game_id:
                        continue

                    # Fetch and sync reviews (uses 1 API request)
                    reviews_synced = await self._sync_game_reviews(opencritic_game_id, internal_game_id)
                    await self._update_game_critic_aggregates(internal_game_id)

                    # Set last_review_sync_at on the game
                    game_obj = await self.db.get(Game, internal_game_id)
                    if game_obj:
                        game_obj.last_review_sync_at = datetime.now(timezone.utc)

                    # Mark as synced
                    await self._add_synced_game_id(opencritic_game_id)
                    synced_ids.add(opencritic_game_id)

                    stats["games_synced"] += 1
                    stats["reviews_synced"] += reviews_synced

                    print(f"  Synced {reviews_synced} reviews")

                    # Save progress periodically
                    if stats["games_synced"] % 50 == 0:
                        await self._set_games_queue(games_queue)
                        print(f"Progress: {stats['games_synced']} games synced, {stats['reviews_synced']} reviews")

            pending_game = None
            if continuous:
                phase = "recent OpenCritic ID reconciliation"
                reconcile_stats = await self._reconcile_recent_id_window(synced_ids)
                stats["id_reconcile_discovered"] += reconcile_stats["discovered"]
                stats["games_synced"] += reconcile_stats["games_synced"]
                stats["reviews_synced"] += reconcile_stats["reviews_synced"]

                phase = "missing or stale release dates"
                recheck_stats = await self._refresh_recent_unreleased_games(
                    synced_ids, scheduled=scheduled, review_days=review_refresh_days
                )
                stats["unreleased_games_rechecked"] += recheck_stats["games_checked"]
                stats["release_dates_updated"] += recheck_stats["release_dates_updated"]
                stats["reviews_synced"] += recheck_stats["reviews_synced"]

                if synced_ids:
                    audit = await self.audit_catalog_gaps(limit=self.SCHEDULED_CATALOG_GAP_CHECKS)
                    stats["games_synced"] += audit["games_synced"]
                    stats["reviews_synced"] += audit["reviews_synced"]
                    print(f"  Historical OpenCritic gaps checked: {audit['ids_checked']}")

            # Clear persisted queue on clean completion so next run starts fresh.
            await self._set_games_queue([])

            # Count new entities
            journalists_after = await self.db.execute(select(func.count()).select_from(Journalist))
            outlets_after = await self.db.execute(select(func.count()).select_from(Outlet))

            stats["journalists_discovered"] = (journalists_after.scalar() or 0) - journalists_count_before
            stats["outlets_discovered"] = (outlets_after.scalar() or 0) - outlets_count_before
            stats["requests_used"] = self.service.requests_made
            stats["malformed_games_quarantined"] = self._malformed_games_quarantined

            # Update sync log
            sync_log.status = SyncStatus.COMPLETED
            sync_log.records_processed = stats["games_synced"]
            sync_log.records_created = stats["reviews_synced"]
            sync_log.completed_at = datetime.now(timezone.utc)
            await self.db.commit()

            print(f"\nSync complete:")
            print(f"  Games synced: {stats['games_synced']}")
            print(f"  Reviews synced: {stats['reviews_synced']}")
            print(f"  Games imported from release feeds: {stats['release_feed_discovered']}")
            print(
                "  Out-of-list games discovered via ID reconciliation: "
                f"{stats['id_reconcile_discovered']}"
            )
            print(
                "  Unknown/future-date or unshipped games rechecked: "
                f"{stats['unreleased_games_rechecked']}"
            )
            print(f"  Release dates updated: {stats['release_dates_updated']}")
            print(
                "  Existing games refreshed for new reviews: "
                f"{stats['recent_reviews_refreshed_games']}"
            )
            print(
                "  Reviews synced from existing-game refresh: "
                f"{stats['recent_reviews_refreshed_reviews']}"
            )
            print(
                "  Existing-game refresh failures: "
                f"{stats['recent_reviews_refresh_failed']}"
            )
            print(f"  Malformed OpenCritic games quarantined: {stats['malformed_games_quarantined']}")
            print(f"  New journalists: {stats['journalists_discovered']}")
            print(f"  New outlets: {stats['outlets_discovered']}")
            print(f"  API requests used: {stats['requests_used']}")

        except Exception as e:
            await self.db.rollback()
            if scheduled and isinstance(e, OpenCriticQuotaError):
                if games_queue is not None:
                    if pending_game is not None:
                        games_queue.insert(0, pending_game)
                    await self._set_games_queue(games_queue)
                stats["deferred_reason"] = f"{phase}: {e}"
                stats["requests_used"] = self.service.requests_made
                sync_log.status = SyncStatus.COMPLETED
                sync_log.records_processed = stats["games_synced"]
                sync_log.records_created = stats["reviews_synced"]
                sync_log.error_message = stats["deferred_reason"]
                sync_log.completed_at = datetime.now(timezone.utc)
                await self.db.commit()
                print(f"OpenCritic deferred {phase} after {stats['requests_used']} HTTP attempts: {e}")
                return stats
            sync_log.status = SyncStatus.FAILED
            sync_log.error_message = str(e)
            sync_log.completed_at = datetime.now(timezone.utc)
            await self.db.commit()
            raise
        finally:
            # The service now pools one connection across the whole run instead
            # of building a client per request, so it has to be closed.
            await self.service.aclose()

        return stats

    async def get_sync_status(self) -> Dict[str, Any]:
        """Get current sync status and stats."""
        synced_ids = await self._get_synced_game_ids()
        games_queue = await self._get_games_queue()
        last_skip = int(await self._get_state(self.STATE_LAST_GAME_SKIP, "0"))

        # Get database counts
        games_count = await self.db.execute(select(func.count()).select_from(Game))
        reviews_count = await self.db.execute(select(func.count()).select_from(Review))
        journalists_count = await self.db.execute(select(func.count()).select_from(Journalist))
        outlets_count = await self.db.execute(select(func.count()).select_from(Outlet))

        return {
            "games_synced_total": len(synced_ids),
            "games_in_queue": len(games_queue),
            "last_skip_position": last_skip,
            "database_stats": {
                "games": games_count.scalar() or 0,
                "reviews": reviews_count.scalar() or 0,
                "journalists": journalists_count.scalar() or 0,
                "outlets": outlets_count.scalar() or 0,
            },
        }

    async def reset_sync_state(self) -> None:
        """Reset all sync state (for testing or starting fresh)."""
        # Set proper default values (not empty strings, which break JSON parsing)
        await self._set_state(self.STATE_SYNCED_GAMES, "[]")  # Valid empty JSON array
        await self._set_state(self.STATE_GAMES_QUEUE, "[]")   # Valid empty JSON array
        await self._set_state(self.STATE_LAST_GAME_SKIP, "0")
        print("Sync state reset")

    def _build_scheduled_review_refresh_query(
        self, days: int, min_hours_since_last_sync: Optional[int],
    ):
        now = datetime.now(timezone.utc)
        today = now.date()
        upcoming = Game.release_date > today
        near_upcoming = and_(
            upcoming,
            Game.release_date <= today + timedelta(days=self.SCHEDULED_UPCOMING_PRIORITY_DAYS),
        )
        near_release = Game.release_date.between(
            today - timedelta(days=self.SCHEDULED_RELEASE_PRIORITY_DAYS),
            today + timedelta(days=self.SCHEDULED_UPCOMING_PRIORITY_DAYS),
        )
        regular_cutoff = now - timedelta(hours=self.SCHEDULED_REVIEW_RECHECK_HOURS)
        near_cutoff = now - timedelta(hours=min_hours_since_last_sync or 0)
        return (
            select(Game)
            .where(
                Game.opencritic_id.isnot(None),
                Game.release_date >= today - timedelta(days=days),
                or_(
                    Game.last_review_sync_at.is_(None),
                    Game.last_review_sync_at <= regular_cutoff,
                    and_(near_release, Game.last_review_sync_at <= near_cutoff),
                ),
            )
            .order_by(
                case((near_upcoming, 0), (Game.release_date <= today, 1), else_=2),
                case((upcoming, Game.release_date)).asc().nulls_last(),
                Game.release_date.desc(),
                Game.id.desc(),
            )
        )

    def _build_recent_review_refresh_query(
        self,
        days: int,
        all_games: bool,
        min_hours_since_last_sync: Optional[int] = None,
        opencritic_ids: Optional[List[int]] = None,
        *,
        scheduled: bool = False,
    ):
        """Build query for selecting games whose reviews should be refreshed."""
        if opencritic_ids:
            query = select(Game).where(Game.opencritic_id.in_(opencritic_ids))
        elif all_games:
            query = select(Game).where(Game.opencritic_id.isnot(None))
        elif scheduled:
            return self._build_scheduled_review_refresh_query(days, min_hours_since_last_sync)
        else:
            now = datetime.now(timezone.utc)
            cutoff_date = (now - timedelta(days=days)).date()
            created_window_days = max(days, self.MATCH_NEW_GAME_GRACE_DAYS)
            created_cutoff_date = (now - timedelta(days=created_window_days)).date()
            created_cutoff_dt = datetime.combine(
                created_cutoff_date,
                datetime.min.time(),
                tzinfo=timezone.utc,
            )
            query = select(Game).where(
                Game.opencritic_id.isnot(None),
                or_(
                    and_(
                        Game.release_date.isnot(None),
                        Game.release_date >= cutoff_date,
                    ),
                    Game.created_at >= created_cutoff_dt,
                ),
            )

        if min_hours_since_last_sync is not None and min_hours_since_last_sync > 0:
            stale_cutoff = datetime.now(timezone.utc) - timedelta(
                hours=min_hours_since_last_sync
            )
            query = query.where(
                or_(
                    Game.last_review_sync_at.is_(None),
                    Game.last_review_sync_at < stale_cutoff,
                )
            )

        return query.order_by(
            Game.last_review_sync_at.asc().nulls_first(),
            Game.release_date.desc().nulls_last(),
            Game.created_at.desc().nulls_last(),
            Game.id.desc(),
        )

    async def _get_recent_review_refresh_games(
        self,
        days: int,
        limit: Optional[int],
        all_games: bool,
        min_hours_since_last_sync: Optional[int] = None,
        opencritic_ids: Optional[List[int]] = None,
        *,
        scheduled: bool = False,
    ) -> List[Game]:
        """Fetch candidate games for review refresh."""
        query = self._build_recent_review_refresh_query(
            days=days,
            all_games=all_games,
            min_hours_since_last_sync=min_hours_since_last_sync,
            opencritic_ids=opencritic_ids,
            scheduled=scheduled,
        )
        if limit:
            query = query.limit(limit)

        result = await self.db.execute(query)
        return result.scalars().all()

    async def _refresh_games_reviews(
        self, games: List[Game], *, strict: bool = False, skip_empty_review_feeds: bool = False,
    ) -> Dict[str, int]:
        """Refresh metadata + reviews for provided games."""
        stats = {
            "games_refreshed": 0,
            "reviews_synced": 0,
            "games_skipped": 0,
            "games_failed": 0,
        }

        for game_id, title in [(game.id, game.title) for game in games]:
            try:
                game = await self.db.get(Game, game_id)
                if game is None:
                    stats["games_skipped"] += 1
                    continue
                # Skip deprecated merged games
                if game.opencritic_id in self.GAME_MERGES:
                    print(f"Skipping merged game: {game.title} (OC {game.opencritic_id})")
                    stats["games_skipped"] += 1
                    continue

                print(f"Refreshing: {game.title} (OC ID: {game.opencritic_id})")

                # Check if any deprecated games merge INTO this one
                # If so, also fetch reviews from those deprecated OC IDs
                merged_from = [
                    deprecated_oc_id
                    for deprecated_oc_id, canonical_oc_id in self.GAME_MERGES.items()
                    if canonical_oc_id == game.opencritic_id
                ]

                # Re-fetch game details to update top_critic_score, etc.
                if strict:
                    game_data = await self._get_discovery_game(game.opencritic_id)
                    if not game_data:
                        raise RuntimeError(f"No OpenCritic details for game {game.opencritic_id}")
                else:
                    game_data = await self.service.get_game(game.opencritic_id)
                if game_data:
                    transformed = OpenCriticService.transform_game(game_data)
                    await sync_game_source_taxonomy(
                        self.db,
                        game,
                        source="opencritic",
                        source_labels=extract_opencritic_source_labels(game_data),
                    )
                    today = datetime.now(timezone.utc).date()
                    if transformed.get("title"):
                        if game.title != transformed["title"]:
                            game.title = transformed["title"]
                            mark_game_similarity_v3_dirty(game, "game_title")
                    if transformed.get("description") is not None:
                        game.description = transformed["description"]
                    if apply_opencritic_description(game, transformed.get("description")):
                        refresh_game_taxonomy_v2_text(game)
                        mark_game_similarity_v3_dirty(game, "source_text_opencritic")
                    if await self._should_apply_release_date(
                        game,
                        transformed.get("release_date"),
                        today,
                    ):
                        game.release_date = transformed["release_date"]
                    game.top_critic_score = transformed.get("top_critic_score")
                    game.percent_recommended = transformed.get("percent_recommended")
                    game.tier = transformed.get("tier")
                    if transformed.get("image_url"):
                        game.image_url = transformed["image_url"]

                # Re-fetch all reviews (upsert handles deduplication)
                reviews_synced = 0
                if not (
                    skip_empty_review_feeds and game_data
                    and game_data.get("numReviews") == 0 and not game.critic_review_count
                ):
                    reviews_synced = await self._sync_game_reviews(
                        game.opencritic_id, game.id, strict=strict
                    )

                # Also fetch reviews from any merged-in deprecated game IDs
                for deprecated_oc_id in merged_from:
                    extra_reviews = await self._sync_game_reviews(
                        deprecated_oc_id, game.id, strict=strict
                    )
                    reviews_synced += extra_reviews
                    if extra_reviews:
                        print(f"  + {extra_reviews} reviews from merged OC {deprecated_oc_id}")

                await self._update_game_critic_aggregates(game.id)
                game.last_review_sync_at = datetime.now(timezone.utc)
                await self.db.commit()

                stats["games_refreshed"] += 1
                stats["reviews_synced"] += reviews_synced
                print(f"  Synced {reviews_synced} reviews")

            except OpenCriticQuotaError:
                await self.db.rollback()
                raise
            except Exception as e:
                await self.db.rollback()
                print(f"  Error refreshing {title}: {e}")
                stats["games_failed"] += 1

        return stats

    async def refresh_recent_reviews(
        self,
        days: int = 90,
        limit: Optional[int] = None,
        all_games: bool = False,
        min_hours_since_last_sync: Optional[int] = None,
        opencritic_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """
        Re-fetch reviews for recently released games to pick up new reviews.

        Args:
            days: Refresh games released within this many days (default 90).
            limit: Optional limit on number of games to process.
            all_games: If True, refresh ALL games regardless of release date.
            min_hours_since_last_sync: Optional freshness gate. If provided,
                only refresh games whose `last_review_sync_at` is older than
                this many hours (or NULL).
            opencritic_ids: Refresh exactly these games, ignoring the release
                window. For pulling a specific title up to date on demand.

        Returns stats about what was refreshed.
        """
        print(
            "Starting review refresh "
            f"(days={days}, all={all_games}, "
            f"min_hours_since_last_sync={min_hours_since_last_sync}, "
            f"opencritic_ids={opencritic_ids})"
        )

        sync_log = SyncLog(
            source=SyncSource.OPENCRITIC,
            sync_type=SyncType.INCREMENTAL,
            status=SyncStatus.RUNNING,
        )
        self.db.add(sync_log)
        await self.db.commit()
        await self.db.refresh(sync_log)

        try:
            games = await self._get_recent_review_refresh_games(
                days=days,
                limit=limit,
                all_games=all_games,
                min_hours_since_last_sync=min_hours_since_last_sync,
                opencritic_ids=opencritic_ids,
            )

            print(f"Found {len(games)} games to refresh")
            stats = await self._refresh_games_reviews(games, strict=bool(opencritic_ids))
            if opencritic_ids:
                missing_ids = sorted(
                    set(opencritic_ids) - {game.opencritic_id for game in games} - self.GAME_MERGES.keys()
                )
                for opencritic_id in missing_ids:
                    try:
                        data = await self._get_discovery_game(opencritic_id)
                        reviews = await self._import_opencritic_game(data) if data else None
                        if reviews is None:
                            print(f"No publishable OpenCritic game for ID {opencritic_id}")
                            stats["games_failed"] += 1
                            continue
                        stats["games_refreshed"] += 1
                        stats["reviews_synced"] += reviews
                    except OpenCriticQuotaError:
                        await self.db.rollback()
                        raise
                    except Exception as exc:
                        await self.db.rollback()
                        print(f"Error importing OpenCritic game {opencritic_id}: {exc}")
                        stats["games_failed"] += 1

            # Update sync log
            sync_log.status = SyncStatus.FAILED if stats["games_failed"] else SyncStatus.COMPLETED
            sync_log.records_processed = stats["games_refreshed"]
            sync_log.records_created = stats["reviews_synced"]
            sync_log.completed_at = datetime.now(timezone.utc)
            await self.db.commit()

            print(f"\nRefresh complete:")
            print(f"  Games refreshed: {stats['games_refreshed']}")
            print(f"  Reviews synced: {stats['reviews_synced']}")
            print(f"  Failed: {stats['games_failed']}")

        except Exception as e:
            await self.db.rollback()
            sync_log.status = SyncStatus.FAILED
            sync_log.error_message = str(e)
            sync_log.completed_at = datetime.now(timezone.utc)
            await self.db.commit()
            raise
        finally:
            await self.service.aclose()

        return stats

    def _build_match_query(
        self,
        days: Optional[int],
        limit: Optional[int],
        now: datetime,
    ):
        """
        Select games missing a Steam ID or Metacritic slug for the match stage.

        With a day window, games that just became matchable (released or added
        recently, or pre-release with reviews) go first. Games that qualify only
        through the recent OpenCritic ID window are mostly console exclusives
        that will never be on Steam, so they are retried weekly and go last:
        re-searching them every run used to fill the whole batch and push
        launching games past the limit.
        """
        # Match games that are missing either platform identifier.
        query = select(Game).where(
            or_(
                Game.steam_app_id.is_(None),
                Game.metacritic_slug.is_(None),
            )
        )
        mode = "missing Steam ID or Metacritic slug"
        if days is None:
            query = query.order_by(Game.release_date.desc().nulls_last(), Game.id.desc())
        else:
            today = now.date()
            cutoff_date = (now - timedelta(days=days)).date()
            created_cutoff_date = (now - timedelta(days=self.MATCH_NEW_GAME_GRACE_DAYS)).date()
            created_cutoff_dt = datetime.combine(
                created_cutoff_date,
                datetime.min.time(),
                tzinfo=timezone.utc,
            )
            max_opencritic_id_subq = select(func.max(Game.opencritic_id)).scalar_subquery()
            recent_opencritic_condition = and_(
                Game.opencritic_id.isnot(None),
                Game.opencritic_id >= (max_opencritic_id_subq - self.RECENT_ID_RECON_WINDOW),
            )
            published_review_game_ids = (
                select(Review.game_id)
                .where(
                    Review.score_normalized.isnot(None),
                    Review.published_at.isnot(None),
                    Review.published_at <= now,
                )
                .distinct()
                .scalar_subquery()
            )
            release_date_reconcile_condition = and_(
                or_(Game.release_date.is_(None), Game.release_date > today),
                Game.id.in_(published_review_game_ids),
            )
            newly_matchable_condition = or_(
                and_(
                    Game.release_date.isnot(None),
                    Game.release_date >= cutoff_date,
                ),
                Game.created_at >= created_cutoff_dt,
                release_date_reconcile_condition,
            )
            steam_retry_cutoff = now - timedelta(days=self.MATCH_STEAM_RETRY_DAYS)
            steam_retry_due_condition = or_(
                Game.steam_match_last_attempted_at.is_(None),
                Game.steam_match_last_attempted_at < steam_retry_cutoff,
            )
            query = query.where(
                or_(
                    newly_matchable_condition,
                    and_(recent_opencritic_condition, steam_retry_due_condition),
                )
            ).order_by(
                case((newly_matchable_condition, 0), else_=1),
                Game.created_at.desc().nulls_last(),
                Game.release_date.desc().nulls_last(),
                Game.id.desc(),
            )
            mode = (
                f"released in last {days} days, or added in last "
                f"{self.MATCH_NEW_GAME_GRACE_DAYS} days, or release-date reconciliation "
                "needed, or in recent OpenCritic ID window (retried every "
                f"{self.MATCH_STEAM_RETRY_DAYS} days) with missing platform IDs"
            )
        if limit:
            query = query.limit(limit)
        return query, mode

    async def match_games_to_steam(
        self,
        limit: Optional[int] = None,
        days: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Match games in database to Steam app IDs and Metacritic slugs.

        Args:
            limit: Optional limit on number of games to process
            days: Optional release-date filter (only games in last N days)

        Returns:
            Stats about matching results
        """
        from app.services.game_matcher import GameMatcher, STEAM_SEARCH_FAILED

        matcher = GameMatcher()
        now = datetime.now(timezone.utc)

        query, mode = self._build_match_query(days=days, limit=limit, now=now)
        result = await self.db.execute(query)
        games = result.scalars().all()

        print(f"Matching {len(games)} games {mode}...")

        stats = {
            "total": len(games),
            "steam_matched": 0,
            "metacritic_slugs_assigned": 0,
            "matched": 0,
            "failed": 0,
            "steam_unmatched": 0,
        }
        unmatched_games: list[tuple[str, int | None, str]] = []
        processed = 0

        for game in games:
            processed += 1
            try:
                match_result = await matcher.match_game(
                    title=game.title,
                    release_date=game.release_date,
                    opencritic_id=game.opencritic_id,
                )
                # Steam answered, match or not: the weekly retry clock starts.
                # A search Steam never answered leaves it due next run.
                if match_result.get("steam_match_reason") != STEAM_SEARCH_FAILED:
                    game.steam_match_last_attempted_at = now

                if match_result["steam_app_id"]:
                    if game.steam_app_id != match_result["steam_app_id"]:
                        game.steam_app_id = match_result["steam_app_id"]
                        mark_game_similarity_v3_dirty(game, "source_identifier_steam")
                        stats["steam_matched"] += 1
                        stats["matched"] += 1
                        match_reason = match_result.get("steam_match_reason", "matched")
                        # Surface non-default reasons (manual_override, rescue paths)
                        # so cron logs show when fallback logic kicked in.
                        reason_suffix = f" [{match_reason}]" if match_reason != "matched" else ""
                        print(
                            f"  Matched Steam: {game.title} -> "
                            f"{match_result['steam_app_id']}{reason_suffix}"
                        )
                    if await self._sync_single_game_image_from_steam(
                        game,
                        matcher.steam_service,
                    ):
                        print(f"  Added Steam image: {game.title}")
                else:
                    stats["steam_unmatched"] += 1
                    reason = match_result.get("steam_match_reason", "unknown")
                    unmatched_games.append((game.title, game.opencritic_id, reason))

                if match_result["metacritic_slug"] and not game.metacritic_slug:
                    game.metacritic_slug = match_result["metacritic_slug"]
                    mark_game_similarity_v3_dirty(game, "source_identifier_metacritic")
                    stats["metacritic_slugs_assigned"] += 1
                    print(
                        f"  Assigned Metacritic slug: {game.title} -> "
                        f"{match_result['metacritic_slug']}"
                    )

            except Exception as e:
                print(f"  Error matching {game.title}: {e}")
                stats["failed"] += 1

            # Commit every 25 games processed
            if processed % 25 == 0:
                await self.db.commit()
                print(f"  Processed {processed}/{len(games)} games...")

        await self.db.commit()
        await matcher.steam_service.aclose()

        print(
            "\nMatching complete: "
            f"{stats['steam_matched']} Steam IDs matched, "
            f"{stats['metacritic_slugs_assigned']} Metacritic slugs assigned, "
            f"{stats['steam_unmatched']} Steam unmatched, "
            f"{stats['failed']} failed"
        )

        if unmatched_games:
            print(f"\nUnmatched games ({len(unmatched_games)}):")
            for title, oc_id, reason in unmatched_games:
                print(f"  - {title} (OC {oc_id}): {reason}")

        return stats

    async def _sync_single_game_image_from_steam(
        self,
        game: Game,
        steam_service: SteamService,
        *,
        overwrite: bool = False,
    ) -> bool:
        """Fetch and store a game's image from Steam app details."""
        if game.steam_app_id is None:
            return False
        if not overwrite and game.image_url:
            return False

        app_details = await steam_service.get_app_details(game.steam_app_id)
        if not app_details:
            return False

        steam_data = SteamService.transform_app_details(app_details, game.steam_app_id)
        image_url = steam_data.get("image_url")
        if not image_url or game.image_url == image_url:
            return False

        game.image_url = image_url
        return True

    async def backfill_game_images_from_steam(
        self,
        limit: Optional[int] = None,
        days: Optional[int] = None,
        *,
        overwrite: bool = False,
    ) -> Dict[str, Any]:
        """Backfill missing game images from Steam for games with Steam app IDs."""
        steam_service = SteamService()

        query = select(Game).where(Game.steam_app_id.isnot(None))
        mode = "with Steam app IDs"

        if not overwrite:
            query = query.where(or_(Game.image_url.is_(None), Game.image_url == ""))
            mode = "with Steam app IDs and missing images"

        if days is not None:
            now = datetime.now(timezone.utc)
            cutoff_date = (now - timedelta(days=days)).date()
            query = query.where(
                Game.release_date.isnot(None),
                Game.release_date >= cutoff_date,
            )
            mode = f"{mode}, released in the last {days} days"

        query = query.order_by(Game.release_date.desc().nulls_last(), Game.id.desc())
        if limit:
            query = query.limit(limit)

        result = await self.db.execute(query)
        games = result.scalars().all()

        print(f"Backfilling Steam images for {len(games)} games {mode}...")

        stats = {
            "total": len(games),
            "updated": 0,
            "skipped": 0,
            "failed": 0,
        }

        processed = 0

        try:
            for game in games:
                processed += 1
                try:
                    updated = await self._sync_single_game_image_from_steam(
                        game,
                        steam_service,
                        overwrite=overwrite,
                    )
                    if updated:
                        stats["updated"] += 1
                        print(f"  Updated image: {game.title}")
                    else:
                        stats["skipped"] += 1
                except Exception as exc:
                    print(f"  Error updating image for {game.title}: {exc}")
                    stats["failed"] += 1

                if processed % 10 == 0 or processed == len(games):
                    await self.db.commit()
                    print(
                        f"  Processed {processed}/{len(games)} games "
                        f"({stats['updated']} updated, {stats['skipped']} skipped, {stats['failed']} failed)"
                    )
        finally:
            await self.db.commit()
            await steam_service.aclose()

        print(
            "\nSteam image backfill complete: "
            f"{stats['updated']} updated, "
            f"{stats['skipped']} skipped, "
            f"{stats['failed']} failed"
        )
        return stats


async def run_daily_sync(
    continuous: bool = True,
    full_scan: bool = False,
    stale_pages_before_stop: int = SyncOrchestrator.DEFAULT_STALE_PAGES_BEFORE_STOP,
    auto_refresh_recent_reviews: bool = True,
    review_refresh_days: int = SyncOrchestrator.AUTO_REVIEW_REFRESH_DAYS,
    review_refresh_limit: Optional[int] = SyncOrchestrator.AUTO_REVIEW_REFRESH_LIMIT,
    review_refresh_min_hours: int = SyncOrchestrator.AUTO_REVIEW_REFRESH_MIN_HOURS,
):
    """Convenience function to run the sync.
    
    Args:
        continuous: If True, keep fetching until all games are synced.
        full_scan: If True, scan the entire OpenCritic catalog.
        stale_pages_before_stop: Incremental mode stop threshold.
        auto_refresh_recent_reviews: Whether to refresh existing recent games
            for new critic reviews after ingesting new games.
        review_refresh_days: Auto-review-refresh recency window (days).
        review_refresh_limit: Max games to refresh in the auto pass.
        review_refresh_min_hours: Skip games refreshed within this many hours.
    """
    async with async_session_maker() as db:
        orchestrator = SyncOrchestrator(db)
        return await orchestrator.run_daily_sync(
            continuous=continuous,
            full_scan=full_scan,
            stale_pages_before_stop=stale_pages_before_stop,
            auto_refresh_recent_reviews=auto_refresh_recent_reviews,
            review_refresh_days=review_refresh_days,
            review_refresh_limit=review_refresh_limit,
            review_refresh_min_hours=review_refresh_min_hours,
        )


async def get_sync_status():
    """Convenience function to get sync status."""
    async with async_session_maker() as db:
        orchestrator = SyncOrchestrator(db)
        return await orchestrator.get_sync_status()


async def refresh_recent_reviews(
    days: int = 90,
    limit: Optional[int] = None,
    all_games: bool = False,
    min_hours_since_last_sync: Optional[int] = None,
):
    """Convenience function to refresh recent reviews."""
    async with async_session_maker() as db:
        orchestrator = SyncOrchestrator(db)
        return await orchestrator.refresh_recent_reviews(
            days=days,
            limit=limit,
            all_games=all_games,
            min_hours_since_last_sync=min_hours_since_last_sync,
        )
