"""Keep the spine catalog of the Criterion Collection.

Wikidata is the source. Two SPARQL queries, one
for individual releases and one for collector sets, merge into one
cached release list keyed by spine. The monthly refresh task applies
the list to the library. It marks the releases of owned films. It
creates file-less catalog records for spines that the library does not
have. It keeps the inventory of /library/criterion-collection current.

The release list is the last good copy. It has no expiry. A
weekly task fetches it again. A failed fetch keeps the old copy. The
page and the import never query Wikidata. They read the stored copy
through stored_criterion_releases. If there is no copy, they get an
empty list, and 1 refresh goes on the user-request queue.

The refresh job goes to the queue under the name
"app.criterion.criterion_catalog.refresh_criterion_collection_info". The
record-creation path imports the TMDB functions of app.metadata.tmdb_refresh
inside functions.
"""

import json
import re
import time
import traceback
import unicodedata

import requests

from flask import current_app
from werkzeug.local import LocalProxy

from app.tasks import enqueue_task
from app import db, get_app
from app.cache import MISS, cached_json
from app.metadata.tmdb_apply import tmdb_json_or
from app.models import CatalogExclusion, Movie, TVSeries

# Wikidata models Criterion spine numbers as property P12279, TMDB movie
# ids as P4947, and publication dates as P577. The query takes the
# earliest publication year, because a film has one date per release.
#
# Wikidata can keep a name only as the default label for all languages
# ("mul"), with no English label. The label service does not read that
# label on its own. Thus, each query names the two: English first, then
# the default label.
#
# Some releases are TV series. TMDB has a different id for a series,
# property P4983.

CRITERION_SPARQL_QUERY = """
SELECT ?spine ?tmdbId ?filmLabel
       (MIN(YEAR(?date)) AS ?year)
       (SAMPLE(?criterionId) AS ?criterionId)
       (SAMPLE(?tvId) AS ?tmdbTvId) WHERE {
  ?film wdt:P12279 ?spine .
  OPTIONAL { ?film wdt:P4947 ?tmdbId . }
  OPTIONAL { ?film wdt:P4983 ?tvId . }
  OPTIONAL { ?film wdt:P9584 ?criterionId . }
  OPTIONAL { ?film wdt:P577 ?date . }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en,mul". }
}
GROUP BY ?spine ?film ?filmLabel ?tmdbId
"""


# A box set has the spine number on the Wikidata item of the set itself.
# The member films are linked through P527 ("has part"). This query maps
# each member to the spine and the title of its set.

CRITERION_SETS_SPARQL_QUERY = """
SELECT ?spine ?setLabel ?tmdbId ?filmLabel
       (MIN(YEAR(?date)) AS ?year)
       (SAMPLE(?criterionId) AS ?criterionId) WHERE {
  ?set wdt:P12279 ?spine .
  ?set wdt:P527 ?film .
  OPTIONAL { ?film wdt:P4947 ?tmdbId . }
  OPTIONAL { ?film wdt:P9584 ?criterionId . }
  OPTIONAL { ?film wdt:P577 ?date . }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en,mul". }
}
GROUP BY ?spine ?set ?setLabel ?film ?filmLabel ?tmdbId
"""


CRITERION_CACHE_KEY = "fitzflix:criterion:releases"

# The time of the last good fetch, in seconds since the epoch. The
# health check reports a copy that is older than CRITERION_STALE_DAYS.

CRITERION_FETCHED_KEY = "fitzflix:criterion:fetched-at"
CRITERION_STALE_DAYS = 15

# A queued refresh holds this key. Thus, many page views queue 1 refresh.

CRITERION_QUEUED_KEY = "fitzflix:criterion:refresh-queued"
CRITERION_QUEUED_SECONDS = 3600


def wikidata_retry_after_seconds(response, default=60, cap=300):
    """Return the seconds to wait after a WDQS 429, from its Retry-After header.

    The header can be absent or can have the shape of an HTTP date. In
    both cases this function returns the default. The cap prevents a
    strange header from stalling a worker.
    """

    try:
        seconds = int(response.headers.get("Retry-After", ""))
    except (TypeError, ValueError):
        seconds = default
    return max(1, min(seconds, cap))


def _wikidata_sparql(url, query, timeout=60):
    """Run one SPARQL query against Wikidata, per its access guidelines.

    WDQS throttles a client with 429 and Retry-After when the client
    exceeds its processing budget. This function obeys the header with
    1 retry, capped. Thus, WDQS keeps polite clients off the
    temporary-ban list. Then the error propagates to the caller. The
    Criterion catalog and the craft awards (app.metadata.awards) use it."""

    contact = current_app.config["SERVER_EMAIL"] or "fitzflix"
    headers = {
        "User-Agent": f"FitzflixBot/1.0 (mailto:{contact})",
        "Accept": "application/sparql-results+json",
        "Accept-Encoding": "gzip,deflate",
    }
    for attempt in range(2):
        r = requests.get(url, params={"query": query}, headers=headers, timeout=timeout)
        if getattr(r, "status_code", None) == 429 and attempt == 0:
            delay = wikidata_retry_after_seconds(r)
            current_app.logger.warning(
                f"Wikidata throttled the query (429); retrying in {delay}s"
            )
            time.sleep(delay)
            continue
        r.raise_for_status()
        return r.json().get("results", {}).get("bindings", [])


WIKIDATA_ITEM_ID = re.compile(r"Q\d+")


def _parse_criterion_binding(binding):
    """Return a SPARQL result row as a release dict, or None if the spine is bad."""

    spine = binding.get("spine", {}).get("value", "")
    if not spine.isdigit():
        return None

    tmdb_id = binding.get("tmdbId", {}).get("value", "")
    title = (binding.get("filmLabel", {}).get("value") or "").strip()

    # An item with no label in the language of the query gets its item
    # id as the label ("Q1219923"). That is not a title.

    if WIKIDATA_ITEM_ID.fullmatch(title):
        title = ""
    year = binding.get("year", {}).get("value", "")

    # Wikidata can give a film the id of a series too. The film id wins.
    # Thus, a release is a series only if it has no film id.

    tmdb_tv_id = binding.get("tmdbTvId", {}).get("value", "")
    is_series = tmdb_tv_id.isdigit() and not tmdb_id.isdigit()

    # "title" is uppercase for matching. "label" keeps the casing of
    # Wikidata for display. The catalog page shows the releases that the
    # library has no record for.

    return {
        "spine_number": int(spine),
        "tmdb_id": int(tmdb_id) if tmdb_id.isdigit() else None,
        "tmdb_tv_id": int(tmdb_tv_id) if is_series else None,
        "title": title.upper(),
        "label": title,
        "year": int(year) if year.isdigit() else None,
        "criterion_film_id": binding.get("criterionId", {}).get("value") or None,
        "set_title": None,
    }


def add_series_details(releases, stored):
    """Give each release that is a TV series its TMDB name, year and poster.

    The details go in the "series" key of the release. The catalog page
    reads them there. Thus, the page never queries TMDB, and an unowned
    series needs no record. A failed query keeps the details of the
    stored copy."""

    if not current_app.config["TMDB_API_KEY"]:
        return
    known = {
        release["tmdb_tv_id"]: release["series"]
        for release in stored
        if release.get("tmdb_tv_id") and release.get("series")
    }
    for release in releases:
        tmdb_tv_id = release.get("tmdb_tv_id")
        if not tmdb_tv_id:
            continue
        details = tmdb_json_or(f"/tv/{tmdb_tv_id}", None, None)
        if not details:
            release["series"] = known.get(tmdb_tv_id)
            continue
        first_year = (details.get("first_air_date") or "")[:4]
        release["series"] = {
            "name": details.get("name"),
            "year": int(first_year) if first_year.isdigit() else None,
            "poster_path": details.get("poster_path"),
        }


def get_criterion_collection_from_wikidata(force_refresh=False):
    """Fetch the Criterion Collection spine numbers from Wikidata.

    Access obeys the data-access guidelines of Wikidata. The client sends
    a descriptive User-Agent with a contact address. It sends 1 SPARQL
    query with a narrow scope. Redis keeps the last good result with no
    expiry. The weekly refresh and the monthly refresh force a new fetch.
    Only the queue tasks call this function. The page and the import
    call stored_criterion_releases.
    """

    url = current_app.config["WIKIDATA_SPARQL_URL"]
    if not url:
        return []

    if not force_refresh:
        cached = cached_json(CRITERION_CACHE_KEY)
        if cached is not MISS:
            return cached

    criterion_collection = []
    for binding in _wikidata_sparql(url, CRITERION_SPARQL_QUERY):
        release = _parse_criterion_binding(binding)
        if release:
            criterion_collection.append(release)

    standalone_count = len(criterion_collection)

    # The standalone releases come first. Thus, a film that has its own
    # release and also a set membership keeps its own spine. The matching
    # lookups keep the first entry per film.

    for binding in _wikidata_sparql(url, CRITERION_SETS_SPARQL_QUERY):
        release = _parse_criterion_binding(binding)
        if release:
            set_title = (binding.get("setLabel", {}).get("value") or "").strip()
            # A set with no English label echoes its Q-id. A stored
            # set title is never replaced. Thus, the Q-id would become the
            # permanent title and the name of a Plex collection.
            if WIKIDATA_ITEM_ID.fullmatch(set_title):
                set_title = ""
            release["set_title"] = set_title or None
            criterion_collection.append(release)

    # A glitch of the endpoint can return few rows or none. Such a list
    # must not replace the last good copy. Each query gets the rule on
    # its own. On the sum, a box-set query that answered with no
    # rows passed, and every set title went until the next weekly fetch.

    stored = cached_json(CRITERION_CACHE_KEY)
    stored = stored if stored is not MISS else []
    stored_sets = sum(1 for release in stored if release.get("set_title"))
    fetched_sets = len(criterion_collection) - standalone_count
    for label, fetched, stored_count, minimum in (
        ("standalone", standalone_count, len(stored) - stored_sets, 1),
        # A first fetch can find no set member. That is no glitch.
        ("box-set", fetched_sets, stored_sets, 1 if stored_sets else 0),
    ):
        if fetched < max(minimum, stored_count // 2):
            raise ValueError(
                f"Wikidata returned {fetched} {label} Criterion releases, "
                f"against {stored_count} stored. The stored copy stays"
            )

    add_series_details(criterion_collection, stored)
    current_app.redis.set(CRITERION_CACHE_KEY, json.dumps(criterion_collection))
    current_app.redis.set(CRITERION_FETCHED_KEY, int(time.time()))
    current_app.logger.info(
        f"Fetched {len(criterion_collection)} Criterion Collection releases "
        f"from Wikidata"
    )
    return criterion_collection


def stored_criterion_releases():
    """Return the stored releases. Never query Wikidata.

    If there is no stored copy, return an empty list and queue 1 refresh.
    The page and the import call this function. Then a slow Wikidata
    cannot stall a web request or an import.
    """

    cached = cached_json(CRITERION_CACHE_KEY)
    if cached is not MISS:
        return cached
    enqueue_criterion_releases_refresh()
    return []


def enqueue_criterion_releases_refresh():
    """Queue 1 fetch of the releases, unless a fetch is already queued."""

    if not current_app.config.get("WIKIDATA_SPARQL_URL"):
        return
    if not current_app.redis.set(
        CRITERION_QUEUED_KEY, 1, nx=True, ex=CRITERION_QUEUED_SECONDS
    ):
        return
    enqueue_task(
        "app.criterion.criterion_catalog.refresh_criterion_releases",
        # A page waits for the stored releases. Thus, the fetch uses the
        # request workers, not the maintenance queue of the weekly cron.
        queue="request",
        description="Fetching the Criterion Collection releases from Wikidata",
    )


def refresh_criterion_releases():
    """Fetch the releases again and store them (a queue task).

    A failed fetch keeps the last good copy. The task runs weekly, and
    when a reader finds no stored copy."""

    with app.app_context():
        try:
            get_criterion_collection_from_wikidata(force_refresh=True)
        except Exception:
            current_app.logger.warning(traceback.format_exc())
            current_app.logger.warning(
                "The Criterion releases fetch failed. The last good copy stays"
            )
        finally:
            current_app.redis.delete(CRITERION_QUEUED_KEY)
        return True


def criterion_releases_age_days(redis):
    """Return the age in days of the stored releases, or None if unknown."""

    fetched = redis.get(CRITERION_FETCHED_KEY)
    if not fetched:
        return None
    return (time.time() - int(fetched)) / 86400


def _index_release(index, key, release):
    """Add 1 release to a lookup. The first release of a film wins.

    A film can have its own release and also a set membership. The
    standalone release comes first and keeps its spine. A later set
    release gives its set title to that entry. The stored
    release itself does not change."""

    first = index.get(key)
    if first is None:
        index[key] = release
    elif release.get("set_title") and not first.get("set_title"):
        index[key] = dict(first, set_title=release["set_title"])


def criterion_release_lookups(criterion_collection):
    """Index Criterion releases by TMDB id and by (title, year)."""

    by_tmdb_id = {}
    by_title_year = {}
    for release in criterion_collection:
        if release.get("tmdb_id"):
            _index_release(by_tmdb_id, release["tmdb_id"], release)
        if release.get("title") and release.get("year"):
            _index_release(by_title_year, (release["title"], release["year"]), release)
    return by_tmdb_id, by_title_year


def stored_title_year_release(movie):
    """Return the stored release that has the title and year of a movie, or None.

    This is the fallback match of assign_criterion_release. It reads the
    releases that Redis stores, and it never queries Wikidata. Without a
    stored copy, the result is None."""

    stored = cached_json(CRITERION_CACHE_KEY)
    if stored is MISS or not (movie.title and movie.year):
        return None
    _, by_title_year = criterion_release_lookups(stored)
    return by_title_year.get((movie.title.upper(), movie.year))


def set_title_key(title):
    """Return the key under which the database compares 2 set titles.

    The column collation of MariaDB (utf8mb4_general_ci) ignores letter
    case, accents and the spaces at the end. The test database does not.
    Thus, the rule is in Python, and each reader of a set title uses it.
    The key follows the collation for case, accents, the spaces at the
    end, the sharp s and the dotless i. It is not the full weight table
    of the collation. The test of this function lists the pairs that a
    SELECT on the production server confirmed."""

    # The collation gives the sharp s the weight of 1 "s". casefold makes
    # "ss" of it. The dotless i has no decomposition.

    plain = title.rstrip(" ").replace("ß", "s").replace("ı", "i")
    decomposed = unicodedata.normalize("NFD", plain)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def set_title_spellings(exclude_movie_id=None):
    """Return {set title key: 1 stored spelling} for each set title.

    The spelling of a key is the lowest of its stored spellings. Thus,
    the choice does not change from 1 call to the next. exclude_movie_id
    leaves out the set title of that movie. The query reads every row,
    not DISTINCT. DISTINCT on MariaDB keeps only 1 of the equal titles."""

    query = db.session.query(Movie.criterion_set_title).filter(
        Movie.criterion_set_title.isnot(None)
    )
    if exclude_movie_id is not None:
        query = query.filter(Movie.id != exclude_movie_id)
    spellings = {}
    for title in sorted({title for (title,) in query}):
        spellings.setdefault(set_title_key(title), title)
    return spellings


def stored_set_title(title, movie_id=None):
    """Return the set title to store for a movie, or None.

    The spaces around the title go. A set title of a different movie that
    the database compares as equal gives its spelling. Thus, a typing
    slip or a Wikidata label never makes a second spelling of a set."""

    title = (title or "").strip()
    if not title:
        return None
    return set_title_spellings(movie_id).get(set_title_key(title), title)


def record_set_title(movie, title):
    """Store the set title that the admin typed for a movie.

    A movie that joins a set takes the spelling of the set. A movie that
    has the set title already, and gets it in a different spelling,
    corrects the set: each movie of the set takes the new spelling.
    Without this rule, 2 movies of a set take back the spelling of each
    other, and the admin can never correct it."""

    typed = (title or "").strip()
    current = movie.criterion_set_title
    if not (typed and current and set_title_key(typed) == set_title_key(current)):
        movie.criterion_set_title = stored_set_title(typed, movie.id)
        return
    key = set_title_key(typed)
    members = Movie.query.filter(Movie.criterion_set_title.isnot(None)).all()
    for member in members:
        if set_title_key(member.criterion_set_title) == key:
            member.criterion_set_title = typed


def assign_criterion_release(movie, by_tmdb_id, by_title_year):
    """Record the Criterion spine number of a movie if a release matches.

    A TMDB id match is exact. Title and year are the fallback for the
    movies that have no TMDB match yet. A box-set member gets the spine
    and the title of its set. Wikidata does not model the in-print
    status. Thus, this function keeps the existing values and gives new
    matches optimistic defaults. It never overwrites a hand-curated set
    title.
    """

    release = by_tmdb_id.get(movie.tmdb_id) if movie.tmdb_id else None
    if release is None and movie.title and movie.year:
        release = by_title_year.get((movie.title.upper(), movie.year))
    if release is None:
        return False

    movie.criterion_spine_number = release["spine_number"]
    if release.get("criterion_film_id"):
        movie.criterion_film_id = release["criterion_film_id"]
    if release.get("set_title") and movie.criterion_set_title == None:
        movie.criterion_set_title = stored_set_title(release["set_title"], movie.id)
    if movie.criterion_in_print == None:
        movie.criterion_in_print = True
    if movie.criterion_disc_owned == None:
        movie.criterion_disc_owned = False

    current_app.logger.info(
        f"{movie} Assigning Criterion Collection "
        f"spine #{movie.criterion_spine_number}"
    )
    return True


def criterion_series_lookup(releases):
    """Return {TMDB TV id: release} for the releases that are TV series."""

    lookup = {}
    for release in releases:
        if release.get("tmdb_tv_id"):
            lookup.setdefault(release["tmdb_tv_id"], release)
    return lookup


def assign_criterion_series(series, by_tv_id, previous_tmdb_id=None):
    """Record the Criterion release of a TV series if the TMDB id matches.

    The spine number fills only an empty field. Thus, a number that an
    admin typed stays, and so do the 3 fields of the disc. The page id is
    not in the form. Thus, it always comes from the release.

    previous_tmdb_id is the id that the series had before a new match.
    The spine of that release belongs to a different series. Thus, it
    goes first. Return True if a release matches."""

    previous = by_tv_id.get(previous_tmdb_id)
    if (
        previous is not None
        and previous_tmdb_id != series.tmdb_id
        and series.criterion_spine_number == previous["spine_number"]
    ):
        series.criterion_spine_number = None
        series.criterion_film_id = None

    release = by_tv_id.get(series.tmdb_id)
    if release is None:
        return False
    if series.criterion_spine_number is None:
        series.criterion_spine_number = release["spine_number"]
    if release.get("criterion_film_id"):
        series.criterion_film_id = release["criterion_film_id"]
    if series.criterion_in_print is None:
        series.criterion_in_print = True
    if series.criterion_disc_owned is None:
        series.criterion_disc_owned = False
    return True


def assign_stored_criterion_series(series, previous_tmdb_id=None):
    """Record the Criterion release of a series from the stored releases.

    The TMDB refresh of a series calls this, because a new series has no
    TMDB id before it. This never queries Wikidata. Without a stored
    copy, it does nothing."""

    stored = cached_json(CRITERION_CACHE_KEY)
    if stored is not MISS:
        assign_criterion_series(
            series, criterion_series_lookup(stored), previous_tmdb_id
        )


def reassign_stored_criterion_releases():
    """Assign the stored releases to each movie again. Never query Wikidata.

        This applies a change of the assignment rule to the existing records.
    It reads the releases that Redis stores. Return the number
        of movies that got a set title, or None if no stored copy exists."""

    criterion_collection = cached_json(CRITERION_CACHE_KEY)
    if criterion_collection is MISS:
        return None
    by_tmdb_id, by_title_year = criterion_release_lookups(criterion_collection)
    set_titles = 0
    for movie in Movie.query.all():
        had_set_title = movie.criterion_set_title is not None
        assign_criterion_release(movie, by_tmdb_id, by_title_year)
        if not had_set_title and movie.criterion_set_title is not None:
            set_titles += 1
    by_tv_id = criterion_series_lookup(criterion_collection)
    for series in TVSeries.query.all():
        assign_criterion_series(series, by_tv_id)
    db.session.commit()
    return set_titles


def create_criterion_catalog_records(criterion_collection, by_tmdb_id, by_title_year):
    """Create file-less Movie records for the spine releases that the
    library has no record of. Thus, the whole Criterion catalog is
    first-class.

    The prestige of Criterion makes every spine film worth a permanent
    record. A durable record keeps its poster, overview, genres, and
    awards in the database instead of a cache of 1 week.
    This function creates the records under the
    Wikidata label. The enqueued TMDB refresh renames each record to the
    canonical title and year of TMDB. That is the standard behavior of
    tmdb_movie_apply. Thus, a later import of the film matches the
    record by title and year and attaches its files. It does not create
    a duplicate. This function skips the releases without a year,
    because title and year are the identity of a record. It returns the
    number of records created. The internal commit runs before this
    function returns. Thus, the enqueued refreshes can see their rows.
    """

    # The TMDB record functions are in app.metadata.tmdb_refresh. The import is lazy.
    # Thus, the module import direction stays one-way.

    from app.metadata.tmdb_refresh import find_or_create_tmdb_movie

    tmdb_ids = [
        release["tmdb_id"] for release in criterion_collection if release.get("tmdb_id")
    ]
    existing = {
        tmdb_id
        for (tmdb_id,) in db.session.query(Movie.tmdb_id).filter(
            Movie.tmdb_id.in_(tmdb_ids or [0])
        )
    }
    # This function never creates a hand-excluded id again. See
    # CatalogExclusion. An example is Wikidata junk, such as an
    # unfinished film with a stale TMDB id.
    excluded = {tmdb_id for (tmdb_id,) in db.session.query(CatalogExclusion.tmdb_id)}
    to_refresh = []
    created_count = 0
    for release in criterion_collection:
        tmdb_id = release.get("tmdb_id")
        if not tmdb_id or tmdb_id in existing or not release.get("year"):
            continue
        if tmdb_id in excluded:
            continue
        title = release.get("label")

        # A release with no title (an item id label) waits for a
        # Wikidata label. The title and year are the identity of a record.

        if not title:
            continue
        existing.add(tmdb_id)
        movie, created = find_or_create_tmdb_movie(
            tmdb_id, title, release["year"], keep_detached=True
        )
        if movie is None:
            continue
        assign_criterion_release(movie, by_tmdb_id, by_title_year)
        created_count += created
        # An adopted title and year record, with the TMDB id attached
        # now, needs the refresh as much as a new record. Every record
        # that has no stamp needs it.
        if movie.tmdb_data_as_of is None:
            to_refresh.append(movie)
    db.session.commit()
    for movie in to_refresh:
        enqueue_task(
            "app.metadata.tmdb_refresh.refresh_tmdb_info",
            "Movies",
            movie.id,
            movie.tmdb_id,
            # A bulk discovery refreshes on the maintenance queue. Thus,
            # it does not crowd out the refreshes that a user asks for.
            queue="maintenance",
            description=f"Refreshing TMDB data for '{movie.title} ({movie.year})'",
        )
    return created_count


def refresh_criterion_collection_info(movie_id=None):
    """Refresh the Criterion Collection information from Wikidata.

    This task runs monthly on the 18th. Criterion announces the new
    titles of each month at approximately the 15th. Some days give
    Wikidata time to catch up. A full refresh forces a new fetch. A
    single-movie refresh uses the cache of 1 week. A full refresh also
    creates records for the spine releases that the library has never
    seen. Thus, new announcements join the catalog as first-class films
    automatically.
    """

    with app.app_context():
        try:

            # If the user specified one movie, update the Criterion
            # Collection info for only that movie. If not, update all.

            # Fetch and check the releases before the first read of the
            # movie table. The fetch can take minutes, with a
            # throttle sleep. Under REPEATABLE READ, a snapshot that was
            # open for that time fails the UPDATE of a row that another
            # worker changed.

            criterion_collection = get_criterion_collection_from_wikidata(
                force_refresh=movie_id is None
            )

            if movie_id:
                movies = Movie.query.filter_by(id=movie_id).all()

            else:
                movies = Movie.query.all()
            by_tmdb_id, by_title_year = criterion_release_lookups(criterion_collection)

            matched = 0
            for movie in movies:
                if assign_criterion_release(movie, by_tmdb_id, by_title_year):
                    matched += 1

            created = 0
            matched_series = 0
            if movie_id is None:
                by_tv_id = criterion_series_lookup(criterion_collection)
                matched_series = sum(
                    assign_criterion_series(series, by_tv_id)
                    for series in TVSeries.query.all()
                )
                created = create_criterion_catalog_records(
                    criterion_collection, by_tmdb_id, by_title_year
                )

            db.session.commit()
            current_app.logger.info(
                f"Matched {matched} of {len(movies)} movie(s) and "
                f"{matched_series} TV series against "
                f"{len(criterion_collection)} Criterion Collection releases, "
                f"created {created} catalog record(s)"
            )

        except Exception:
            current_app.logger.error(traceback.format_exc())
            db.session.rollback()

        else:
            return True


# This is the app instance of this process. Fitzflix resolves it lazily.
# Thus, an import of this module from a process that already has an
# application does not build a second one.

app = LocalProxy(get_app)
