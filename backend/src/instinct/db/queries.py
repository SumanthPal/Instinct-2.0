from PIL import Image
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional
import uuid
import requests
from io import BytesIO
import httpx
from postgrest.exceptions import APIError


from instinct.db.supabase_client import (
    supabase,
    get_supabase_url,
    get_supabase_secret_key,
)
from instinct.storage import get_storage
from instinct.tools.logger import logger
from instinct.utils.images import cdn_url

# Columns get_club_by_instagram returns, and so what GET /club/{handle} sends.
# It deliberately omits `embedding` (1536 floats) and `search_vector`: they are
# search internals and put ~30 KB on every club page (#92). This is an
# allow-list, so a column added to `clubs` later is NOT returned until it is
# added here too.
CLUB_DETAIL_COLUMNS = (
    "id, name, instagram_handle, profile_pic, description, updated_at, "
    "followers, following, club_links, last_scraped, profile_image_path, "
    "needs_embedding_update, last_embedding_update"
)


def with_cdn_image(club: Dict) -> Dict:
    """Swap a club's stored profile_image_path for its CDN URL (None if no image)."""
    club["profile_image_path"] = cdn_url(club.get("profile_image_path"))
    return club


def normalize_handle(instagram_handle: str) -> str:
    """Lower-case a handle and strip whitespace and a leading @.

    Instagram handles are case-insensitive, so "@BlockchainUCI " and
    "blockchainuci" name the same account and must find the same club row.
    """
    return (instagram_handle or "").strip().lstrip("@").strip().lower()


def _like_literal(value: str) -> str:
    """Escape LIKE wildcards (handles often contain "_") so ilike means equality."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SupabaseQueries:
    def __init__(self):
        """Initialize the Supabase client"""
        self.supabase = supabase

    @property
    def SUPABASE_URL(self) -> Optional[str]:
        """Supabase project URL, read at use time (see supabase_client)."""
        return get_supabase_url()

    @property
    def SUPABASE_SECRET_KEY(self) -> Optional[str]:
        """Supabase secret key (replaces the legacy `service_role` key, #50)."""
        return get_supabase_secret_key()

    def get_category_id(self, category_name: str) -> Optional[str]:
        """Get the UUID for a category by name, or None if it doesn't exist"""
        response = (
            self.supabase.table("categories")
            .select("id")
            .eq("name", category_name)
            .execute()
        )

        if response.data and len(response.data) > 0:
            return response.data[0]["id"]
        return None

    def ensure_category_exists(self, category_name: str) -> str:
        """Ensure a category exists, creating it if necessary, and return its ID"""
        existing_id = self.get_category_id(category_name)
        if existing_id:
            return existing_id

        # Create new category
        response = (
            self.supabase.table("categories").insert({"name": category_name}).execute()
        )

        if response.data and len(response.data) > 0:
            logger.info(f"Created new category: {category_name}")
            return response.data[0]["id"]
        else:
            logger.error(f"Failed to create category: {category_name}")
            raise Exception(f"Failed to create category: {category_name}")

    # ----- Club Methods -----

    def _find_club_by_handle(
        self, columns: str, instagram_handle: str
    ) -> Optional[Dict]:
        """Find a club by handle, ignoring case and a leading @.

        New rows store a lowercase handle, so an exact match uses the unique
        clubs_instagram_handle_key index. Older mixed-case rows still match
        through a fallback ilike, which a scrape needs so it updates that row
        instead of inserting a duplicate club.
        """
        handle = normalize_handle(instagram_handle)
        if not handle:
            return None
        exact = (
            self.supabase.table("clubs")
            .select(columns)
            .eq("instagram_handle", handle)
            .limit(1)
            .execute()
        )
        if exact.data:
            return exact.data[0]
        response = (
            self.supabase.table("clubs")
            .select(columns)
            .ilike("instagram_handle", _like_literal(handle))
            .order("id")
            .limit(1)
            .execute()
        )
        return response.data[0] if response.data else None

    def get_club_by_instagram(self, instagram_handle: str) -> Optional[Dict]:
        """Fetch a club by Instagram handle, without its search vectors."""
        return self._find_club_by_handle(CLUB_DETAIL_COLUMNS, instagram_handle)

    def upsert_club(self, club_info: Dict) -> str:
        """Create or update a club and assign categories"""
        instagram_handle = normalize_handle(club_info.get("Instagram Handle", ""))
        if not instagram_handle:
            raise ValueError("Instagram handle is required")
        club_name = (club_info.get("Club Name") or "").strip()

        # Prepare club data. The name is set below so that a scrape that found
        # no trustworthy name never overwrites the stored one.
        club_data = {
            "profile_pic": club_info.get("Profile Picture", ""),
            "description": " ".join(club_info.get("Description", [])),
            "updated_at": datetime.now().isoformat(),
            "followers": club_info.get("Followers", 0),
            "following": club_info.get("Following", 0),
            "club_links": club_info.get("Club Links", []),
            "profile_image_path": club_info.get("profile_image_path", None),
        }

        # Check if club exists
        existing_club = self.get_club_by_instagram(instagram_handle)

        if existing_club:
            # Update existing club, keeping its stored handle and, without a
            # trustworthy scraped name, its stored name.
            club_id = existing_club["id"]
            if club_name:
                club_data["name"] = club_name
            self.supabase.table("clubs").update(club_data).eq("id", club_id).execute()
            logger.info(f"Updated club: {club_data.get('name', existing_club['name'])}")
        else:
            # Create new club
            club_data["name"] = club_name or instagram_handle
            club_data["instagram_handle"] = instagram_handle
            response = self.supabase.table("clubs").insert(club_data).execute()
            if response.data and len(response.data) > 0:
                club_id = response.data[0]["id"]
                logger.info(f"Created new club: {club_data['name']}")
            else:
                logger.error(f"Failed to create club: {club_data['name']}")
                raise Exception(f"Failed to create club: {club_data['name']}")

        return club_id

    def assign_categories_to_club(self, club_id: str, categories: List[str]) -> None:
        """Assign categories to a club"""
        # First, get all current category assignments
        existing_assignments = (
            self.supabase.table("clubs_categories")
            .select("category_id")
            .eq("club_id", club_id)
            .execute()
        )
        existing_category_ids = (
            [item["category_id"] for item in existing_assignments.data]
            if existing_assignments.data
            else []
        )

        # Get/create all category IDs
        category_id_map = {cat: self.ensure_category_exists(cat) for cat in categories}
        new_category_ids = list(category_id_map.values())

        # Categories to add
        categories_to_add = [
            id for id in new_category_ids if id not in existing_category_ids
        ]

        # Categories to remove
        categories_to_remove = [
            id for id in existing_category_ids if id not in new_category_ids
        ]

        # Add new categories
        if categories_to_add:
            assignments = [
                {"club_id": club_id, "category_id": cat_id}
                for cat_id in categories_to_add
            ]
            self.supabase.table("clubs_categories").insert(assignments).execute()
            logger.info(f"Added {len(categories_to_add)} categories to club {club_id}")

        # Remove old categories
        if categories_to_remove:
            for cat_id in categories_to_remove:
                self.supabase.table("clubs_categories").delete().eq(
                    "club_id", club_id
                ).eq("category_id", cat_id).execute()
            logger.info(
                f"Removed {len(categories_to_remove)} categories from club {club_id}"
            )

    # ----- Post Methods -----

    def get_post_by_instagram_id(self, instagram_post_id: str) -> Optional[Dict]:
        """Get a post by its Instagram post ID"""
        response = (
            self.supabase.table("posts")
            .select("*")
            .eq("determinant", instagram_post_id)
            .execute()
        )

        if response.data and len(response.data) > 0:
            return response.data[0]
        return None

    def upsert_post(self, club_id: str, post_data: Dict) -> str:
        """Create or update a post"""
        instagram_post_id = post_data.get("post_url", "").split("/")[-2]
        if not instagram_post_id:
            raise ValueError("Instagram post ID could not be determined")

        # Prepare post data
        post_to_insert = {
            "club_id": club_id,
            "post_id": instagram_post_id,
            "caption": post_data.get("", ""),
            "image_url": post_data.get("image_url", ""),
            "posted": post_data.get("posted", datetime.now().isoformat()),
        }

        # Check if post exists
        existing_post = self.get_post_by_instagram_id(instagram_post_id)

        if existing_post:
            # Update existing post
            post_id = existing_post["id"]
            self.supabase.table("posts").update(post_to_insert).eq(
                "id", post_id
            ).execute()
            logger.info(f"Updated post: {instagram_post_id}")
        else:
            # Create new post
            response = self.supabase.table("posts").insert(post_to_insert).execute()
            if response.data and len(response.data) > 0:
                post_id = response.data[0]["id"]
                logger.info(f"Created new post: {instagram_post_id}")
            else:
                logger.error(f"Failed to create post: {instagram_post_id}")
                raise Exception(f"Failed to create post: {instagram_post_id}")

        return post_id

    # ----- Event Methods -----

    def get_event_by_post_id(self, post_id: str) -> Optional[Dict]:
        """Get an event by its associated post ID"""
        response = (
            self.supabase.table("events").select("*").eq("post_id", post_id).execute()
        )

        if response.data and len(response.data) > 0:
            return response.data[0]
        return None

    def upsert_event(self, club_id: str, post_id: str, event_data: Dict) -> str:
        """Create or update an event"""
        # Prepare event data
        event_to_insert = {
            "club_id": club_id,
            "post_id": post_id,
            "name": event_data.get("name", "Untitled Event"),
            "date": event_data.get("date", datetime.now().isoformat()),
            "details": event_data.get("details", ""),
            "duration": event_data.get("duration", "1 hour"),
            "parsed": event_data.get("parsed", {}),
        }

        # Check if event exists
        existing_event = self.get_event_by_post_id(post_id)

        if existing_event:
            # Update existing event
            event_id = existing_event["id"]
            self.supabase.table("events").update(event_to_insert).eq(
                "id", event_id
            ).execute()
            logger.info(f"Updated event: {event_to_insert['name']}")
        else:
            # Create new event
            response = self.supabase.table("events").insert(event_to_insert).execute()
            if response.data and len(response.data) > 0:
                event_id = response.data[0]["id"]
                logger.info(f"Created new event: {event_to_insert['name']}")
            else:
                logger.error(f"Failed to create event: {event_to_insert['name']}")
                raise Exception(f"Failed to create event: {event_to_insert['name']}")

        return event_id

    def cleanup_unused_categories(self) -> int:
        """Delete categories that are not associated with any clubs"""
        # First, get all category IDs that are used in clubs_categories
        used_categories_response = (
            self.supabase.table("clubs_categories").select("category_id").execute()
        )
        used_category_ids = (
            {item["category_id"] for item in used_categories_response.data}
            if used_categories_response.data
            else set()
        )

        # Then, get all categories
        all_categories_response = (
            self.supabase.table("categories").select("id").execute()
        )
        all_category_ids = (
            {item["id"] for item in all_categories_response.data}
            if all_categories_response.data
            else set()
        )

        # Find unused categories
        unused_category_ids = all_category_ids - used_category_ids

        # Delete unused categories
        deleted_count = 0
        for cat_id in unused_category_ids:
            self.supabase.table("categories").delete().eq("id", cat_id).execute()
            deleted_count += 1

        logger.info(f"Deleted {deleted_count} unused categories")
        return deleted_count

    def insert_post_link(self, post_data):
        """Insert a minimal post row unless its determinant already exists.

        Existing rows are left untouched: a re-scrape must not reset
        `scrapped`, `club_id` or `created_at` on posts it has already seen.
        Returns the new row's id, or None when the post was already stored.
        """
        response = (
            self.supabase.from_("posts")
            .upsert(
                {
                    "club_id": post_data["club_id"],
                    "post_url": post_data["post_url"],
                    "scrapped": post_data["scrapped"],
                    "determinant": post_data["determinant"],
                    "created_at": post_data["created_at"],
                },
                on_conflict="determinant",
                ignore_duplicates=True,
            )
            .execute()
        )

        # PostgREST returns only inserted rows, so a skipped duplicate is empty.
        return response.data[0]["id"] if response.data else None

    def get_club_by_instagram_handle(self, instagram_handle: str):
        """Fetch the id of the club matching the given Instagram handle."""
        logger.info(f"Fetching club with Instagram handle: {instagram_handle}")
        club = self._find_club_by_handle("id", instagram_handle)
        return club["id"] if club else None

    def get_unscrapped_posts_by_club_id(self, club_id: int, max_attempts: int = 3):
        """Unscrapped posts for a club that have failed fewer than max_attempts times."""
        response = (
            self.supabase.from_("posts")
            .select("id", "post_url", "scrape_attempts")
            .eq("club_id", club_id)
            .eq("scrapped", False)
            .lt("scrape_attempts", max_attempts)
            .execute()
        )

        return response.data or []

    def get_posts_for_rescrape(self, club_id, max_attempts: int = 3):
        """A club's stored posts for --rescrape: every scraped post, plus
        unscraped ones that have failed fewer than max_attempts times."""
        response = (
            self.supabase.from_("posts")
            .select("id", "post_url", "scrape_attempts", "scrapped", "caption")
            .eq("club_id", club_id)
            .or_(f"scrapped.eq.true,scrape_attempts.lt.{int(max_attempts)}")
            .execute()
        )
        return response.data or []

    def record_failed_scrape(self, post_id: str, attempts: int) -> None:
        """Store a post's new failed-attempt count (one scraper runs at a time)."""
        self.supabase.from_("posts").update({"scrape_attempts": attempts}).eq(
            "id", post_id
        ).execute()

    def check_if_post_is_parsed(self, post_id: uuid) -> bool:
        response = (
            self.supabase.table("posts")
            .select("id")
            .eq("parsed", False)
            .eq("id", post_id)
            .limit(1)
            .execute()
        )

        if response.data:
            return False  # post_id already exists
        return True  # post_id not found, so it's not parsed yet

    def posts_to_parse(self, username):
        club_id = self.get_club_by_instagram_handle(username)
        response = (
            self.supabase.table("posts")
            .select("id")
            .eq("parsed", False)
            .eq("club_id", club_id)
            # A post link stored before its page is scraped has no caption.
            # Parsing it would find no events, so wait until it is scraped.
            .not_.is_("caption", "null")
            .neq("caption", "")
            .execute()
        )
        return response.data

    def get_post_date_and_caption(self, post_id) -> tuple:
        """
        Get the posting date and caption for a post.

        Args:
            post_id (uuid): ID of the post

        Returns:
            Tuple of (posted_date, caption)
        """
        response = (
            self.supabase.table("posts")
            .select("posted", "caption")
            .eq("id", post_id)  # Fixed this line - use "id" instead of "post_id"
            .limit(1)
            .execute()
        )

        if response.data:
            post = response.data[0]
            return post["posted"], post["caption"]

        raise ValueError(f"Post with ID {post_id} not found.")

    def insert_event(self, event_data: dict):
        """
        Insert a new event into the events table.

        Args:
            event_data (dict): Event data containing club_id, post_id, name, date, details, duration, and parsed

        Returns:
            The inserted event data
        """
        response = self.supabase.table("events").insert(event_data).execute()

        return response.data

    def update_post_by_id(self, post_id: "uuid", update_data: dict):
        """
        Update a post by its ID with the given update data.

        Args:
            post_id (uuid): ID of the post to update
            update_data (dict): Dictionary containing the fields to update

        Returns:
            The updated post data
        """
        response = (  # Fixed typo here - 'response' instead of 'reponse'
            self.supabase.from_("posts").update(update_data).eq("id", post_id).execute()
        )

        return response.data

    def get_calendar_file(self, club_id: str) -> Optional[str]:
        """
        Get the ICS content for a club from the database

        Args:
            club_id (str): The UUID of the club

        Returns:
            Optional[str]: The ICS content if found, None otherwise
        """
        response = (
            self.supabase.from_("calendar_files")
            .select("ics_content")
            .eq("club_id", club_id)
            .limit(1)
            .execute()
        )

        if response.data and len(response.data) > 0:
            return response.data[0]["ics_content"]
        return None

    def save_calendar_file(self, club_id: str, ics_content: str) -> str:
        """
        Save the ICS content to the database

        Args:
            club_id (str): The UUID of the club
            ics_content (str): The ICS content to save

        Returns:
            str: The UUID of the saved calendar file
        """
        # Check if a calendar file already exists for this club
        existing_response = (
            self.supabase.from_("calendar_files")
            .select("id")
            .eq("club_id", club_id)
            .limit(1)
            .execute()
        )

        if existing_response.data and len(existing_response.data) > 0:
            # Update existing record
            calendar_id = existing_response.data[0]["id"]
            response = (
                self.supabase.from_("calendar_files")
                .update({"ics_content": ics_content})
                .eq("id", calendar_id)
                .execute()
            )
            logger.info(f"Updated calendar file for club {club_id}")
            return calendar_id
        else:
            # Insert new record
            response = (
                self.supabase.from_("calendar_files")
                .insert({"club_id": club_id, "ics_content": ics_content})
                .execute()
            )

            if response.data and len(response.data) > 0:
                logger.info(f"Created new calendar file for club {club_id}")
                return response.data[0]["id"]
            else:
                logger.error(f"Failed to create calendar file for club {club_id}")
                raise Exception(f"Failed to create calendar file for club {club_id}")

    def get_events_for_club(self, club_id: str) -> List[Dict]:
        """
        Get all events for a club from the events table

        Args:
            club_id (str): The UUID of the club

        Returns:
            List[Dict]: List of event records
        """
        response = (
            self.supabase.table("events").select("*").eq("club_id", club_id).execute()
        )

        return response.data if response.data else []

    def get_all_campus_events(
        self,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> List[Dict]:
        """
        Get all events from all clubs campus-wide with pagination and date filtering

        Args:
            start_date: Filter events after this date
            end_date: Filter events before this date
            limit: Maximum number of events to return (use very high number for all)
            offset: Pagination offset

        Returns:
            List[Dict]: List of event records with club information
        """

        # Fetch events with club info in a single efficient query
        query = self.supabase.table("events").select(
            "*, clubs(id, name, instagram_handle, profile_image_path)"
        )

        # Apply date filters at database level for efficiency
        if start_date:
            query = query.gte("date", start_date.isoformat())
        if end_date:
            query = query.lte("date", end_date.isoformat())

        # Order by date (upcoming events first)
        query = query.order("date", desc=False)

        # Apply pagination - if limit is very high, we want all events
        # Note: Supabase postgrest has a max-rows config, default is often 1000
        # For production, you may need to increase this in Supabase settings
        if limit >= 10000:
            # When requesting all events, use a very high limit
            # This will return up to the Supabase max-rows limit
            response = query.limit(100000).execute()
        elif offset > 0 or limit < 1000:
            # Use range for traditional pagination
            response = query.range(offset, offset + limit - 1).execute()
        else:
            # Use limit for mid-range requests
            response = query.limit(limit).execute()

        events = response.data if response.data else []

        # Log the count for debugging
        print(f"Fetched {len(events)} events (limit={limit}, offset={offset})")

        # Add CDN prefix to club profile images
        for event in events:
            if event.get("clubs"):
                with_cdn_image(event["clubs"])

        return events

    # PostgREST caps a response at max-rows (1000 on Supabase), so the
    # date-range query reads in pages of this size until a short page.
    EVENTS_PAGE_SIZE = 1000

    def get_events_in_range(
        self,
        start: Optional[date],
        end: Optional[date],
        handles: Optional[List[str]] = None,
        category: Optional[str] = None,
    ) -> List[Dict]:
        """Events dated from `start` through `end` (inclusive), by date then id.

        Either bound may be None for an open end. events.date holds naive
        America/Los_Angeles wall-clock times, so the dates compare directly:
        start 00:00 <= date < (end + 1 day) 00:00. Each row has the
        /events/campus-wide shape plus `categories`, the names of its club's
        categories (events carry no category of their own), and
        `post_image_url`, the linked post's image (None without one).
        """
        club_embed = "clubs!inner" if handles else "clubs"
        columns = (
            f"*, {club_embed}(id, name, instagram_handle, profile_image_path, "
            "categories(name)), posts(image_path)"
        )
        if category:
            # A second, aliased inner embed keeps only events whose club has
            # the category, without trimming the club's full category list.
            columns += ", category_filter:clubs!inner(categories!inner(name))"

        events: List[Dict] = []
        while True:
            query = self.supabase.table("events").select(columns)
            if start:
                query = query.gte("date", start.isoformat())
            if end:
                query = query.lt("date", (end + timedelta(days=1)).isoformat())
            if handles:
                query = query.in_("clubs.instagram_handle", handles)
            if category:
                query = query.eq("category_filter.categories.name", category)
            offset = len(events)
            page = (
                query.order("date")
                .order("id")
                .range(offset, offset + self.EVENTS_PAGE_SIZE - 1)
                .execute()
            ).data or []
            events.extend(page)
            if len(page) < self.EVENTS_PAGE_SIZE:
                break

        for event in events:
            event.pop("category_filter", None)
            club = event.get("clubs") or {}
            event["categories"] = [
                c["name"] for c in club.pop("categories", None) or []
            ]
            with_cdn_image(club)
            # Post images are stored without an extension and served as .jpg,
            # as in GET /club/{handle}/posts.
            post = event.pop("posts", None) or {}
            event["post_image_url"] = cdn_url(post.get("image_path"), ".jpg")
        return events

    def check_if_post_is_scrapped(self, post_id: str) -> bool:
        """Check if a post has already been scrapped"""
        response = (
            self.supabase.table("posts")
            .select("scrapped")
            .eq("id", post_id)
            .limit(1)
            .execute()
        )

        if response.data and len(response.data) > 0:
            return response.data[0]["scrapped"]
        return False

    def check_if_post_is_photo_reloaded(self, post_id: str) -> bool:
        """Check if a post has already been scrapped"""
        response = (
            self.supabase.table("posts")
            .select("photo_reload")
            .eq("id", post_id)
            .limit(1)
            .execute()
        )

        if response.data and len(response.data) > 0:
            return response.data[0]["photo_reload"]
        return False

    async def get_user_from_token(self, token: str):
        # Remove "Bearer " if present
        token = token.replace("Bearer ", "")

        url = self.SUPABASE_URL
        api_key = self.SUPABASE_SECRET_KEY
        if not url or not api_key:
            raise RuntimeError(
                "Supabase is not configured: missing SUPABASE_URL and/or "
                "SUPABASE_SECRET_KEY in the environment; cannot verify user "
                "tokens."
            )

        async with httpx.AsyncClient() as client:
            response = await client.get(
                f"{url}/auth/v1/user",
                headers={
                    "Authorization": f"Bearer {token}",
                    # `apikey` accepts the new sb_secret_… format unchanged; it
                    # is forwarded verbatim, not parsed as a JWT.
                    "apikey": api_key,
                },
            )

        if response.status_code != 200:
            return None

        return response.json()

    def download_and_upload_img(self, image_url: str, storage_path: str):
        """Download, compress, and mirror an Instagram image through S3 storage."""
        response = requests.get(image_url, timeout=30)
        if response.status_code != 200:
            logger.error(f"Error fetching image for mirroring: {response.status_code}")
            raise RuntimeError(f"Failed to download image: {response.status_code}")

        try:
            img = Image.open(BytesIO(response.content))
            compressed_io = BytesIO()
            img.convert("RGB").save(compressed_io, format="JPEG", quality=85)
            compressed_io.seek(0)
        except Exception as exc:
            logger.error("Failed to load image into Pillow")
            raise RuntimeError("Failed to process downloaded image") from exc

        if not storage_path.lower().endswith((".jpg", ".jpeg")):
            storage_path += ".jpg"

        try:
            uploaded_path = get_storage().upload(
                storage_path, compressed_io, content_type="image/jpeg"
            )
            logger.info(
                f"Successfully mirrored image to object storage: {uploaded_path}"
            )
            return uploaded_path
        except Exception as exc:
            logger.error(f"Failed to mirror image to object storage: {exc}")
            raise

    def get_clubs_paginated(
        self, offset: int, limit: int, category: Optional[str] = None
    ) -> Dict:
        """Fetch clubs with database-level pagination and optional category filtering"""
        if category:
            # Filter in Python so the total and each club's full category list
            # are right; there is no category RPC.
            return self._get_clubs_paginated_fallback(offset, limit, category)

        try:
            query = (
                self.supabase.table("clubs")
                .select(
                    "id, name, instagram_handle, profile_image_path, description, followers, categories(name)",
                    count="exact",
                )
                .range(offset, offset + limit - 1)
                .order("name")
            )

            response = query.execute()

            clubs = response.data if response.data else []
            total_count = response.count if response.count is not None else 0

            # Add CDN prefix only when needed
            for club in clubs:
                with_cdn_image(club)

            return {"clubs": clubs, "total": total_count}

        except Exception as e:
            logger.error(f"Error in get_clubs_paginated: {str(e)}")
            return self._get_clubs_paginated_fallback(offset, limit)

    def _get_clubs_paginated_fallback(
        self, offset: int, limit: int, category: Optional[str] = None
    ) -> Dict:
        """Fallback method using client-side filtering (less efficient)"""

        # Get only essential fields
        query = self.supabase.table("clubs").select(
            "id, name, instagram_handle, profile_image_path, description, followers, categories(name)"
        )

        if category:
            # This is less efficient but works without stored procedures
            all_clubs_response = query.execute()
            all_clubs = all_clubs_response.data if all_clubs_response.data else []

            # Filter by category
            filtered_clubs = []
            for club in all_clubs:
                if club.get("categories") and any(
                    cat.get("name") == category for cat in club.get("categories", [])
                ):
                    filtered_clubs.append(club)

            total_count = len(filtered_clubs)
            clubs = filtered_clubs[offset : offset + limit]
        else:
            response = query.range(offset, offset + limit - 1).execute()
            clubs = response.data if response.data else []

            # Get total count separately
            count_response = (
                self.supabase.table("clubs").select("id", count="exact").execute()
            )
            total_count = (
                count_response.count if count_response.count is not None else 0
            )

        # Add CDN prefix
        for club in clubs:
            with_cdn_image(club)

        return {"clubs": clubs, "total": total_count}

    def search_clubs_optimized(
        self, query: str, offset: int, limit: int, category: Optional[str] = None
    ) -> Dict:
        """Optimized search with database-level pagination"""

        try:
            # Use RPC for complex search operations
            response = self.supabase.rpc(
                "search_clubs_paginated",
                {
                    "search_query": query,
                    "page_offset": offset,
                    "page_limit": limit,
                    "filter_category": category,
                },
            ).execute()

            clubs = response.data if response.data else []
            # Every row carries the full match count (COUNT(*) OVER ()).
            total_count = clubs[0]["total_count"] if clubs else 0
            for club in clubs:
                club.pop("total_count", None)
            if not clubs and offset > 0:
                # A page past the end has no rows to read the count from.
                first = self.supabase.rpc(
                    "search_clubs_paginated",
                    {
                        "search_query": query,
                        "page_offset": 0,
                        "page_limit": 1,
                        "filter_category": category,
                    },
                ).execute()
                total_count = first.data[0]["total_count"] if first.data else 0

            # Add CDN prefix to profile images
            for club in clubs:
                with_cdn_image(club)

            return {"clubs": clubs, "total": total_count}

        except Exception as e:
            logger.warning(f"RPC search failed, falling back to basic search: {str(e)}")
            # Fallback to basic text search - get all matches first, then paginate
            response = (
                self.supabase.table("clubs")
                .select(
                    "id, name, instagram_handle, profile_image_path, description, categories(name)"
                )
                .text_search("search_vector", query)
                .execute()
            )

            all_matches = response.data if response.data else []

            # Apply category filter if provided
            if category:
                filtered_matches = [
                    club
                    for club in all_matches
                    if any(
                        cat.get("name") == category
                        for cat in club.get("categories", [])
                    )
                ]
                all_matches = filtered_matches

            # Calculate total and apply pagination manually
            total_count = len(all_matches)
            clubs = all_matches[offset : offset + limit]

            # Add CDN prefix to profile images for fallback results
            for club in clubs:
                with_cdn_image(club)

            return {"clubs": clubs, "total": total_count}

    def get_club_manifest_optimized(
        self, category: Optional[str], limit: int, select_fields: str
    ) -> List[Dict]:
        """Optimized club manifest with selective field loading"""

        include_categories = "categories" in select_fields

        if category:
            # An inner join on a second, aliased categories embed drops clubs
            # outside the category in SQL, before the limit, and leaves the
            # categories(name) embed with each club's full list.
            select_fields += ", category_filter:categories!inner(name)"
        query = self.supabase.table("clubs").select(select_fields)
        if category:
            query = query.eq("category_filter.name", category)

        response = query.order("name").limit(limit).execute()
        clubs = response.data if response.data else []

        # Process manifest data
        manifest = []
        for club in clubs:
            manifest_item = {
                "id": club["id"],
                "name": club["name"],
                "instagram_handle": club["instagram_handle"],
            }

            # Add profile pic if requested
            if "profile_image_path" in select_fields:
                manifest_item["profile_pic"] = (
                    cdn_url(club.get("profile_image_path")) or ""
                )

            # Add categories if requested
            if include_categories:
                manifest_item["categories"] = [
                    cat["name"] for cat in club.get("categories", [])
                ]

            manifest.append(manifest_item)

        # Cache the result

        return manifest

    def get_posts_by_club_id(
        self, club_id: str, limit: int = 10, offset: int = 0
    ) -> Dict:
        """One page of a club's posts, newest first, and the club's post total.

        Errors propagate: an empty page here must mean the club has no posts
        or the page is past the end.
        """
        try:
            response = (
                self.supabase.table("posts")
                .select("id, post_url, caption, image_path, posted", count="exact")
                .eq("club_id", club_id)
                # Only scraped posts: a stored link has no caption, image or
                # date yet, and posted desc would sort it first (nulls first).
                .eq("scrapped", True)
                # id breaks ties so posts sharing a `posted` value page stably.
                .order("posted", desc=True, nullsfirst=False)
                .order("id")
                .range(offset, offset + limit - 1)
                .execute()
            )
        except APIError as e:
            # With count=exact, PostgREST answers an offset past the last row
            # with 416 PGRST103 instead of an empty page. Return the empty page
            # with the real total, as the request is valid.
            if e.code != "PGRST103":
                raise
            counted = (
                self.supabase.table("posts")
                .select("id", count="exact")
                .eq("club_id", club_id)
                .eq("scrapped", True)
                .limit(1)
                .execute()
            )
            return {"posts": [], "total": counted.count or 0}

        return {"posts": response.data or [], "total": response.count or 0}

    def get_recent_posts_by_club_ids(
        self, club_ids: List[str], limit: int
    ) -> List[Dict]:
        """The newest `limit` posts of each club in `club_ids`, in one request.

        PostgREST limits an embedded resource per parent row, so selecting the
        clubs with their posts embedded gives a top-N per club without a SQL
        function. Unknown ids simply match no club. Only scraped posts count.
        Rows come back flat, each with its club_id, newest first.
        """
        response = (
            self.supabase.table("clubs")
            .select("id, posts(id, club_id, post_url, caption, image_path, posted)")
            .in_("id", club_ids)
            # Filters the embedded posts only; a club with none still comes back.
            .eq("posts.scrapped", True)
            # id breaks ties, as in get_posts_by_club_id.
            .order("posted", desc=True, nullsfirst=False, foreign_table="posts")
            .order("id", foreign_table="posts")
            .limit(limit, foreign_table="posts")
            .execute()
        )
        posts = [p for club in response.data or [] for p in club.get("posts") or []]
        # Newest first across clubs; posts without a date go last.
        posts.sort(key=lambda p: p.get("id") or "")
        posts.sort(key=lambda p: p.get("posted") or "", reverse=True)
        return posts
