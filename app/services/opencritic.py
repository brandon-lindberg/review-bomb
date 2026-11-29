"""
OpenCritic API service.

Fetches critics, outlets, games, and reviews from OpenCritic via RapidAPI.
"""

import asyncio
from datetime import datetime
from time import monotonic
from typing import Optional, List, Dict, Any, Set
from decimal import Decimal

import httpx
from aiolimiter import AsyncLimiter

from app.config import get_settings
from app.services.score_normalizer import ScoreNormalizer

settings = get_settings()

# Rate limit: 100 requests per second (Premium plan - expires after 1 month)
# TODO: Revert to 10 requests/second after premium plan expires
rate_limiter = AsyncLimiter(100, 1)

CONNECT_TIMEOUT_SECONDS = 10.0
READ_TIMEOUT_SECONDS = 30.0

# Backoff between attempts after a network-level failure (DNS, connect, read),
# indexed by attempt number. Longer than the HTTP-status backoff below it: a
# hosted runner can lose name resolution for tens of seconds, and the previous
# 2s/3s pair gave up after five seconds of trouble.
NETWORK_RETRY_BACKOFF_SECONDS = (5, 10, 20)


class OpenCriticAuthError(RuntimeError):
    """Raised when OpenCritic API credentials are missing or invalid."""


class OpenCriticQuotaError(RuntimeError):
    """Raised when a run reaches its budget or the provider quota."""


def _network_retry_backoff(attempt: int) -> int:
    """Seconds to wait before retrying attempt ``attempt`` (0-indexed)."""
    if attempt < len(NETWORK_RETRY_BACKOFF_SECONDS):
        return NETWORK_RETRY_BACKOFF_SECONDS[attempt]
    return NETWORK_RETRY_BACKOFF_SECONDS[-1]


class OpenCriticService:
    """Service for interacting with the OpenCritic API."""

    BASE_URL = "https://opencritic-api.p.rapidapi.com"
    IMAGE_CDN_URL = "https://img.opencritic.com"
    QUOTA_RESERVE = 25
    SCHEDULED_BUDGET_WITHOUT_QUOTA_HEADERS = 800

    @classmethod
    def _normalize_image_url(cls, value: Any) -> Optional[str]:
        """Normalize OpenCritic image references into stable absolute URLs."""
        if not isinstance(value, str):
            return None

        normalized = value.strip()
        if not normalized:
            return None

        if normalized.startswith(("https://", "http://")):
            return normalized

        # OpenCritic sometimes returns protocol-relative CDN URLs like
        # //c.opencritic.com/images/... which should not be prefixed with img.opencritic.com.
        if normalized.startswith("//"):
            return f"https:{normalized}"

        if normalized.startswith("/"):
            return f"{cls.IMAGE_CDN_URL}{normalized}"

        return f"{cls.IMAGE_CDN_URL}/{normalized.lstrip('/')}"

    def __init__(self):
        api_key = (settings.rapidapi_key or "").strip()
        if not api_key:
            raise OpenCriticAuthError(
                "RAPIDAPI_KEY is not configured. Set the environment secret before running sync."
            )

        self.headers = {
            "X-RapidAPI-Key": api_key,
            "X-RapidAPI-Host": settings.opencritic_api_host,
        }
        self._client: Optional[httpx.AsyncClient] = None
        self.requests_made = 0
        self.request_budget: Optional[int] = None
        self.use_provider_quota = False
        self._requests_without_quota = 0
        self._quota_remaining: Optional[int] = None
        self._quota_reset_at: Optional[float] = None

    async def __aenter__(self) -> "OpenCriticService":
        await self._get_client()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close underlying HTTP client."""
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def _get_client(self) -> httpx.AsyncClient:
        """Lazily create and reuse a single AsyncClient.

        A sync run makes thousands of calls (the ID reconcile window alone is
        2,500), and this used to build a fresh client per attempt per request —
        a new DNS lookup, TCP connect and TLS handshake every time. Every other
        HTTP service here already pools (see steam.py, player_scraper.py).

        The connect timeout is deliberately much shorter than the read timeout:
        a runner that has lost name resolution should fail over to the retry
        backoff quickly rather than sitting on the full budget three times.
        """
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    connect=CONNECT_TIMEOUT_SECONDS,
                    read=READ_TIMEOUT_SECONDS,
                    write=READ_TIMEOUT_SECONDS,
                    pool=READ_TIMEOUT_SECONDS,
                ),
                headers=self.headers,
            )
        return self._client

    def _reserve_request(self) -> None:
        """Count each HTTP attempt and keep a margin below the provider limit."""
        if self.request_budget is not None and self.requests_made >= self.request_budget:
            raise OpenCriticQuotaError(
                f"OpenCritic reached this run's {self.request_budget}-request budget."
            )
        if self._quota_reset_at is not None and monotonic() >= self._quota_reset_at:
            self._quota_remaining = None
            self._quota_reset_at = None

        if self._quota_remaining is not None:
            if self._quota_remaining <= self.QUOTA_RESERVE:
                raise OpenCriticQuotaError(
                    f"OpenCritic has {self._quota_remaining} requests left "
                    f"and is protecting a reserve of {self.QUOTA_RESERVE}."
                )
            self._quota_remaining -= 1
        elif self.use_provider_quota:
            if self._requests_without_quota >= self.SCHEDULED_BUDGET_WITHOUT_QUOTA_HEADERS:
                raise OpenCriticQuotaError(
                    f"OpenCritic quota is unavailable and this run reached the "
                    f"{self.SCHEDULED_BUDGET_WITHOUT_QUOTA_HEADERS}-request fallback budget."
                )
            self._requests_without_quota += 1
        self.requests_made += 1

    def _read_quota(self, headers: httpx.Headers) -> None:
        try:
            remaining = max(0, int(headers["X-RateLimit-Requests-Remaining"]))
        except (KeyError, ValueError):
            return
        self._requests_without_quota = 0
        # Parallel responses can arrive out of order. A later arrival must
        # never restore requests that another caller already reserved.
        if self._quota_remaining is None or remaining < self._quota_remaining:
            self._quota_remaining = remaining
        reset = headers.get("X-RateLimit-Requests-Reset", "")
        if reset.isdecimal():
            reset_at = monotonic() + int(reset)
            if self._quota_reset_at is None or reset_at < self._quota_reset_at:
                self._quota_reset_at = reset_at

    async def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        max_retries: int = 3,
        quiet_status_codes: Optional[Set[int]] = None,
        strict: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Make a rate-limited request to the OpenCritic API with retry logic."""
        retryable_status_codes = {429, 500, 502, 503, 504}
        quiet_status_codes = quiet_status_codes or set()
        
        client = await self._get_client()

        for attempt in range(max_retries):
            async with rate_limiter:
                self._reserve_request()
                try:
                    response = await client.request(
                        method,
                        f"{self.BASE_URL}{endpoint}",
                        params=params,
                    )
                    self._read_quota(response.headers)
                    response.raise_for_status()

                    # Handle empty responses
                    if not response.content:
                        if strict:
                            raise RuntimeError(f"Empty OpenCritic response from {endpoint}")
                        print(f"Empty response from {endpoint}")
                        return None

                    return response.json()
                except httpx.HTTPStatusError as e:
                    status_code = e.response.status_code
                    if status_code in {401, 403}:
                        raise OpenCriticAuthError(
                            f"OpenCritic API authentication failed ({status_code}). "
                            "Check RAPIDAPI_KEY and RapidAPI subscription status."
                        ) from e
                    if status_code == 429 and "daily quota" in e.response.text.lower():
                        reset = e.response.headers.get("X-RateLimit-Requests-Reset", "")
                        retry_message = f" It resets in {reset} seconds." if reset.isdecimal() else ""
                        raise OpenCriticQuotaError(
                            f"OpenCritic daily request quota exhausted.{retry_message}"
                        ) from e
                    if status_code in retryable_status_codes and attempt < max_retries - 1:
                        retry_after = e.response.headers.get("Retry-After", "")
                        wait_time = (2 ** attempt) + 1
                        if status_code == 429 and retry_after.isdecimal():
                            wait_time = max(wait_time, min(int(retry_after), 60))
                        print(f"HTTP {status_code} error, retrying in {wait_time}s (attempt {attempt + 1}/{max_retries})...")
                        await asyncio.sleep(wait_time)
                        continue
                    if status_code not in quiet_status_codes:
                        if strict:
                            raise RuntimeError(f"OpenCritic returned HTTP {status_code} for {endpoint}") from e
                        print(f"HTTP error {status_code}: {e.response.text[:200]}")
                    return None
                except httpx.RequestError as e:
                    # Some httpx network errors carry an empty message (a bare
                    # ConnectError, say), which produced log lines that ended at
                    # the colon and said nothing. Always name the type.
                    detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                    if attempt < max_retries - 1:
                        wait_time = _network_retry_backoff(attempt)
                        print(
                            f"Request error on {endpoint}, retrying in {wait_time}s "
                            f"(attempt {attempt + 1}/{max_retries}): {detail}"
                        )
                        await asyncio.sleep(wait_time)
                        continue
                    print(
                        f"Request error on {endpoint} after {max_retries} attempts: {detail}"
                    )
                    if strict:
                        raise RuntimeError(f"OpenCritic request failed for {endpoint}: {detail}") from e
                    return None
                except ValueError as e:
                    # JSON decode error - don't retry
                    if strict:
                        raise RuntimeError(f"Invalid OpenCritic JSON for {endpoint}") from e
                    print(f"JSON decode error for {endpoint}: {e}")
                    return None

        return None

    # =========================================================================
    # Critics (Journalists)
    # =========================================================================

    async def get_critics(self, skip: int = 0, limit: int = 50) -> List[Dict[str, Any]]:
        """
        Fetch list of critics from OpenCritic.

        Args:
            skip: Number of records to skip (pagination)
            limit: Number of records to return

        Returns:
            List of critic data dictionaries
        """
        data = await self._request(
            "GET",
            "/critic",
            params={"skip": skip, "limit": limit},
        )
        return data if isinstance(data, list) else []

    async def get_critic(self, critic_id: int) -> Optional[Dict[str, Any]]:
        """Fetch a single critic by ID."""
        return await self._request("GET", f"/critic/{critic_id}")

    async def get_all_critics(self) -> List[Dict[str, Any]]:
        """Fetch all critics with pagination."""
        all_critics = []
        skip = 0
        limit = 50

        while True:
            critics = await self.get_critics(skip=skip, limit=limit)
            if not critics:
                break
            all_critics.extend(critics)
            if len(critics) < limit:
                break
            skip += limit
            # Minimal delay with premium plan (100 req/s limit)
            await asyncio.sleep(0.01)

        return all_critics

    # =========================================================================
    # Outlets
    # =========================================================================

    async def get_outlets(self, skip: int = 0, limit: int = 50) -> List[Dict[str, Any]]:
        """Fetch list of outlets from OpenCritic."""
        data = await self._request(
            "GET",
            "/outlet",
            params={"skip": skip, "limit": limit},
        )
        return data if isinstance(data, list) else []

    async def get_outlet(self, outlet_id: int) -> Optional[Dict[str, Any]]:
        """Fetch a single outlet by ID."""
        return await self._request("GET", f"/outlet/{outlet_id}")

    async def get_all_outlets(self) -> List[Dict[str, Any]]:
        """Fetch all outlets with pagination."""
        all_outlets = []
        skip = 0
        limit = 50

        while True:
            outlets = await self.get_outlets(skip=skip, limit=limit)
            if not outlets:
                break
            all_outlets.extend(outlets)
            if len(outlets) < limit:
                break
            skip += limit
            # Minimal delay with premium plan (100 req/s limit)
            await asyncio.sleep(0.01)

        return all_outlets

    # =========================================================================
    # Games
    # =========================================================================

    async def get_games(
        self,
        skip: int = 0,
        limit: int = 50,
        sort: str = "date",
    ) -> List[Dict[str, Any]]:
        """Fetch list of games from OpenCritic."""
        data = await self._request(
            "GET",
            "/game",
            params={"skip": skip, "limit": limit, "sort": sort},
        )
        return data if isinstance(data, list) else []

    async def get_game(
        self,
        game_id: int,
        quiet_missing: bool = False,
        *,
        strict: bool = False,
        max_retries: int = 3,
    ) -> Optional[Dict[str, Any]]:
        """Fetch a single game by ID with full details."""
        return await self._request(
            "GET",
            f"/game/{game_id}",
            quiet_status_codes={400, 404} if quiet_missing else None,
            max_retries=max_retries,
            **({"strict": True} if strict else {}),
        )

    async def get_release_feed(self, feed: str) -> List[Dict[str, Any]]:
        """Fetch a release or popularity feed independently of catalog order."""
        data = await self._request("GET", f"/game/{feed}", strict=True)
        if not isinstance(data, list):
            raise RuntimeError(f"Invalid OpenCritic {feed} feed")
        return data

    async def search_games(self, query: str) -> List[Dict[str, Any]]:
        """Search for games by title."""
        data = await self._request(
            "GET",
            "/game/search",
            params={"criteria": query},
        )
        return data if isinstance(data, list) else []

    async def get_all_games(
        self,
        batch_size: int = 20,
    ) -> List[Dict[str, Any]]:
        """
        Fetch all games from OpenCritic.

        Uses descending date sort to get newest games first.
        """
        all_games = []
        skip = 0

        while True:
            # Fetch games batch
            games = await self.get_games(skip=skip, limit=batch_size, sort="date")
            if not games:
                break
            all_games.extend(games)

            # Advance by the number of records actually returned.
            skip += len(games)
            # Minimal delay with premium plan (100 req/s limit)
            await asyncio.sleep(0.01)

        return all_games

    # =========================================================================
    # Reviews
    # =========================================================================

    async def get_game_reviews(
        self,
        game_id: int,
        batch_size: int = 20,
        *,
        strict: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fetch all reviews for a specific game (paginated)."""
        all_reviews: List[Dict[str, Any]] = []
        skip = 0

        while True:
            data = await self._request(
                "GET",
                f"/reviews/game/{game_id}",
                params={"skip": skip, "limit": batch_size},
                **({"strict": True, "max_retries": 6} if strict else {}),
            )
            if strict and not isinstance(data, list):
                raise RuntimeError(f"Invalid OpenCritic reviews for game {game_id}")
            reviews = data if isinstance(data, list) else []
            if not reviews:
                break

            all_reviews.extend(reviews)

            if len(reviews) < batch_size:
                break

            skip += len(reviews)
            # Keep within RapidAPI limits while paginating.
            await asyncio.sleep(0.01)

        return all_reviews

    async def get_critic_reviews(
        self,
        critic_id: int,
        skip: int = 0,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Fetch reviews by a specific critic."""
        data = await self._request(
            "GET",
            f"/reviews/critic/{critic_id}",
            params={"skip": skip, "limit": limit},
        )
        return data if isinstance(data, list) else []

    # =========================================================================
    # Data Transformation Helpers
    # =========================================================================

    @classmethod
    def transform_critic(cls, data: Dict[str, Any]) -> Dict[str, Any]:
        """Transform OpenCritic critic data to our model format."""
        # Handle image_url which can be a string or dict with size variants
        image_url = data.get("imageSrc")
        if isinstance(image_url, dict):
            image_url = image_url.get("og") or image_url.get("lg") or image_url.get("sm")
        image_url = cls._normalize_image_url(image_url)

        return {
            "opencritic_id": data.get("id"),
            "name": data.get("name", "Unknown"),
            "image_url": image_url,
            "bio": None,  # OpenCritic doesn't provide bios
        }

    @classmethod
    def transform_outlet(cls, data: Dict[str, Any]) -> Dict[str, Any]:
        """Transform OpenCritic outlet data to our model format."""
        # Handle logo_url which can be a string or dict with size variants
        logo_url = data.get("imageSrc")
        if isinstance(logo_url, dict):
            # Prefer 'og' (original), then 'lg', then 'sm'
            logo_url = logo_url.get("og") or logo_url.get("lg") or logo_url.get("sm")
        logo_url = cls._normalize_image_url(logo_url)

        return {
            "opencritic_id": data.get("id"),
            "name": data.get("name", "Unknown"),
            "website_url": data.get("externalUrl"),
            "logo_url": logo_url,
        }

    @classmethod
    def transform_game(cls, data: Dict[str, Any]) -> Dict[str, Any]:
        """Transform OpenCritic game data to our model format."""
        release_date = None
        release_date_str = data.get("firstReleaseDate")
        if release_date_str:
            try:
                release_date = datetime.fromisoformat(
                    release_date_str.replace("Z", "+00:00")
                ).date()
            except (ValueError, TypeError):
                pass

        # Handle image_url which can be a string or dict with size variants
        image_url = data.get("imageSrc")
        if isinstance(image_url, dict):
            image_url = image_url.get("og") or image_url.get("lg") or image_url.get("sm")
        if not image_url:
            banner = data.get("bannerScreenshot")
            if isinstance(banner, dict):
                image_url = banner.get("fullRes") or banner.get("og")
        if not image_url:
            images = data.get("images")
            if isinstance(images, dict):
                box = images.get("box")
                banner = images.get("banner")
                if isinstance(box, dict):
                    image_url = box.get("og") or box.get("sm")
                if not image_url and isinstance(banner, dict):
                    image_url = banner.get("og") or banner.get("sm")
        image_url = cls._normalize_image_url(image_url)

        top_critic_raw = data.get("topCriticScore")
        percent_recommended_raw = data.get("percentRecommended")

        top_critic_score = None
        if top_critic_raw is not None:
            try:
                top_critic_val = float(top_critic_raw)
                if top_critic_val >= 0:
                    top_critic_score = Decimal(str(round(top_critic_val, 2)))
            except (TypeError, ValueError):
                top_critic_score = None

        percent_recommended = None
        if percent_recommended_raw is not None:
            try:
                percent_val = float(percent_recommended_raw)
                if percent_val >= 0:
                    percent_recommended = Decimal(str(round(percent_val, 2)))
            except (TypeError, ValueError):
                percent_recommended = None

        return {
            "opencritic_id": data.get("id"),
            "title": data.get("name", "Unknown"),
            "description": data.get("description"),
            "opencritic_description": data.get("description"),
            "release_date": release_date,
            "top_critic_score": top_critic_score,
            "percent_recommended": percent_recommended,
            "tier": data.get("tier"),
            "image_url": image_url,
        }

    @staticmethod
    def transform_review(data: Dict[str, Any]) -> Dict[str, Any]:
        """Transform OpenCritic review data to our model format."""
        # Parse publication date
        published_at = None
        pub_date_str = data.get("publishedDate")
        if pub_date_str:
            try:
                published_at = datetime.fromisoformat(
                    pub_date_str.replace("Z", "+00:00")
                )
            except (ValueError, TypeError):
                pass

        # Normalize score
        score_raw = str(data.get("score", ""))
        score_scale = None
        normalized_score = None
        detected_scale = None

        # OpenCritic responses have used both `scoreFormat` and `ScoreFormat`.
        score_format = data.get("scoreFormat") or data.get("ScoreFormat") or {}

        # Check if this is a recommendation-based format (not a real numeric score)
        # These outlets don't give numeric scores, so we shouldn't normalize them
        is_recommendation_format = False
        if score_format:
            format_type = score_format.get("type", "").lower()
            format_name = score_format.get("name", "").lower()

            # Detect recommendation-based formats
            recommendation_indicators = [
                "recommend", "binary", "thumbs", "buy", "skip",
                "essential", "award", "badge", "yes/no",
            ]
            if any(ind in format_type or ind in format_name for ind in recommendation_indicators):
                is_recommendation_format = True

            # Also check if base is 0 or 1 (binary) or if there's no real scale
            base = score_format.get("base")
            if base in (0, 1, "0", "1", None):
                is_recommendation_format = True
            elif base:
                score_scale = str(base)

        # Only normalize if this is NOT a recommendation-based format
        if not is_recommendation_format and score_raw:
            normalized_score, detected_scale = ScoreNormalizer.normalize(
                score_raw, score_scale
            )

        return {
            "opencritic_review_id": str(data.get("_id") or data.get("id")),
            "opencritic_critic_id": data.get("Authors", [{}])[0].get("id")
                if data.get("Authors") else None,
            "opencritic_outlet_id": data.get("Outlet", {}).get("id")
                if data.get("Outlet") else None,
            "opencritic_game_id": data.get("game", {}).get("id")
                if isinstance(data.get("game"), dict) else data.get("game"),
            "score_raw": score_raw,
            "score_scale": detected_scale or score_scale,
            "score_normalized": normalized_score,
            "review_url": data.get("externalUrl"),
            "snippet": data.get("snippet"),
            "published_at": published_at,
        }
