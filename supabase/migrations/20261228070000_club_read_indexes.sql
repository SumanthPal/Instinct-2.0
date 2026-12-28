-- Club page reads: posts by club (scraped, newest first) and events by club.
-- posts had only posts_pkey and posts_determinant_key, so GET /club/{handle}/posts
-- sequential-scanned the table twice (the page plus count=exact). events had
-- events_pkey and events_date_id_idx, but nothing on club_id.
--
-- The posts index matches get_posts_by_club_id:
--   club_id = ? AND scrapped = true ORDER BY posted DESC NULLS LAST, id
-- and also the scraper's club_id + scrapped lookups. Not applied to prod here.

create index if not exists posts_club_scrapped_posted_id_idx
  on public.posts (club_id, scrapped, posted desc nulls last, id);

create index if not exists events_club_id_idx
  on public.events (club_id);
