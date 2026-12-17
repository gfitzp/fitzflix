"""Keep the Criterion collections of Plex in step with the library.

Plex collections belong to one library. They do not sync between
libraries. Thus, this module puts the same collections in every Plex
movie library from rules in the database.

The main collection uses the rule of the criterion_collection
reporting view. A main-feature file belongs in it when it is the best
copy of its title group. Its quality must be physical media. Its movie
must have a custom poster and a Criterion spine number that no other
movie with a main feature on physical media shares. Box sets that share
1 spine are not included.
Only a movie with a main feature on physical media counts, because
only such a movie can be in a box-set collection. A catalog
record with no files does not count. There is no extras rule, because
some box-set films have no extras of their own.

Each Criterion box set gets its own collection, named for the
set. A film belongs in it when its movie has the set title and at least
1 main-feature file on physical media. That file does not have to be
the best copy. A set needs 2 films or more. The box-set collections sort
by release date.

The main collection also sorts by release date. It sorted by spine
number for a time, but a film was hard to find in that order.

Each film is 1 item in the main collection. Plex makes 1 item
for each edition of a film. The main collection uses the version with
no edition. A film with editions only uses the first edition by name.
The box-set collections show each edition as its own item, because the
discs of a set hold each version.

Each collection is a mirror. The task adds the films that the rule
selects, and it removes the films that it no longer selects. The match
uses the file path, because the guid lookup of this Plex server returns
nothing. A film matches through any of its files. If many films have no
Plex item, the match is broken. Then the task adds only. It does not
empty the collection.

Plex has no item for a new file until it scans the file. Thus, a sync that
finds a selected film with no Plex item names the film in the log. It also
books 1 more sync for the time after the next full scan. The import of a
film asks Plex to scan the folder of the film. If the film has Criterion
details, the import also books a sync for the time after that scan.
"""

import os
import traceback
import unicodedata
from collections import defaultdict
from datetime import timedelta

import requests

from flask import current_app
from werkzeug.local import LocalProxy

from app.tasks import enqueue_task, record_task_run
from app import db, get_app, safe_job_id
from app.models import File, Movie, RefQuality
from app.criterion.criterion_catalog import set_title_key, set_title_spellings
from app.media.file_ranking import ranked_movie_files
from app.plex.plex_api import plex_get, plex_write
from app.plex.plex_library import ANALYZE_RETRY_MINUTES
from app.playback import plex_player

app = LocalProxy(get_app)

PAGE_SIZE = 500

# The task removes nothing from a collection when more than this part of
# its selected films has no Plex item.

MAX_UNMATCHED_FRACTION = 0.1

# The number of items in each add request. This keeps the URL short.

ADD_BATCH = 100

# A box set with fewer films than this in the library gets no collection.

BOX_SET_MIN_FILMS = 2

# The wait for the full library scan of Plex that sees a new file. The
# scan starts each 15 minutes and needs some minutes.

AFTER_SCAN_DELAY = timedelta(minutes=ANALYZE_RETRY_MINUTES)

# The wait for the folder scan that an import asks for. That scan needs
# less than 1 second, but it waits behind a full scan that runs.

AFTER_IMPORT_DELAY = timedelta(minutes=5)

# The log names this many films with no Plex item. A broken match can
# have hundreds of them.

MAX_NAMED_FILMS = 10

# The collectionSort value of Plex for release date.

SORT_RELEASE = "0"


def _normal(path):
    """Return a path in one Unicode form. Then 2 spellings of a name match."""

    return unicodedata.normalize("NFC", path)


def _one_version(rows):
    """Return {movie id: paths} with 1 version of each film.

    The rows are (movie id, edition, path). The version with no edition
    has priority. A film with editions only keeps the first edition by
    name. Thus, an alternate cut does not become a second item."""

    editions = defaultdict(lambda: defaultdict(set))
    for movie_id, edition, path in rows:
        editions[movie_id][edition or ""].add(path)
    library = current_app.config["LIBRARY_DIR"]
    return {
        movie_id: {
            _normal(os.path.join(library, path)) for path in versions[min(versions)]
        }
        for movie_id, versions in editions.items()
    }


def _films_on_disc():
    """Return the query of the ids of the movies with a main feature on physical media.

    Only such a movie can be a film of a box-set collection."""

    return (
        db.session.query(File.movie_id)
        .join(RefQuality, RefQuality.id == File.quality_id)
        .filter(
            File.movie_id.isnot(None),
            File.feature_type_id.is_(None),
            RefQuality.physical_media == True,
        )
    )


def criterion_paths():
    """Return the absolute paths of the files that belong in the collection.

    A film stays out when another film shares its spine and each of the
    2 has a main feature on physical media. Only such films make a box
    set. A catalog record with no files does not, and a film with
    a digital copy or with extras only does not. A set title alone does
    not keep a film out."""

    shared = (
        db.session.query(Movie.criterion_spine_number)
        .filter(
            Movie.criterion_spine_number.isnot(None),
            Movie.id.in_(_films_on_disc()),
        )
        .group_by(Movie.criterion_spine_number)
        .having(db.func.count(Movie.id) > 1)
    )
    ranked = ranked_movie_files()
    rows = (
        db.session.query(File.movie_id, File.edition, File.file_path)
        .join(ranked, ranked.c.id == File.id)
        .join(Movie, Movie.id == File.movie_id)
        .join(RefQuality, RefQuality.id == File.quality_id)
        .filter(
            ranked.c.rank == 1,
            File.feature_type_id.is_(None),
            Movie.criterion_spine_number.isnot(None),
            Movie.criterion_spine_number.notin_(shared),
            Movie.custom_poster.isnot(None),
            RefQuality.physical_media == True,
        )
        .all()
    )
    return {path for paths in _one_version(rows).values() for path in paths}


def box_set_groups():
    """Return {set title: [paths of 1 film, ...]} for each box set.

    A film is in its set when it has at least 1 main-feature file on
    physical media. Each film gives all of its main-feature paths, of
    every edition. Then each edition is an item of the set, and a
    film matches through the file that Plex has, also a digital copy.
    The set titles that the database compares as equal are 1 set, under
    the spelling of set_title_spellings.
    """

    rows = (
        db.session.query(Movie.criterion_set_title, Movie.id, File.file_path)
        .join(File, File.movie_id == Movie.id)
        .filter(
            Movie.criterion_set_title.isnot(None),
            File.feature_type_id.is_(None),
            Movie.id.in_(_films_on_disc()),
        )
        .all()
    )
    library = current_app.config["LIBRARY_DIR"]
    spellings = set_title_spellings()
    sets = defaultdict(lambda: defaultdict(set))
    for set_title, movie_id, path in rows:
        name = spellings.get(set_title_key(set_title), set_title)
        sets[name][movie_id].add(_normal(os.path.join(library, path)))
    return {
        set_title: list(films.values())
        for set_title, films in sets.items()
        if len(films) >= BOX_SET_MIN_FILMS
    }


# The box sets that the sync made or filled. Only such a set empties
# its Plex collection when it shrinks or when no record names its
# title any more. A hand-made collection was never in the record.
# Thus, the sync never empties it. The key has no TTL.

SYNCED_SETS_KEY = "fitzflix:plex:synced-box-sets"


def _paged(path, params=None):
    """Yield every Metadata entry of a Plex list, one page at a time."""

    start = 0
    while True:
        container = plex_get(
            path,
            params={
                **(params or {}),
                "X-Plex-Container-Start": start,
                "X-Plex-Container-Size": PAGE_SIZE,
            },
        ).get("MediaContainer", {})
        batch = container.get("Metadata", []) or []
        yield from batch
        start += len(batch)
        if not batch or start >= int(container.get("totalSize") or 0):
            return


def _items_by_path(key):
    """Return {part file path: ratingKey} for the movies of a section."""

    items = {}
    for item in _paged(f"/library/sections/{key}/all", {"type": 1}):
        for media in item.get("Media", []) or []:
            for part in media.get("Part", []) or []:
                if part.get("file"):
                    items[_normal(part["file"])] = item["ratingKey"]
    return items


def _uri(machine, keys):
    """Return the library URI that names a list of Plex items."""

    return (
        f"server://{machine}/com.plexapp.plugins.library/library/metadata/"
        + ",".join(keys)
    )


def _sync_collection(section, collections, by_path, groups, name, machine, sort=None):
    """Make 1 collection of 1 movie section match the selected films.

    Each group holds the paths of 1 film. A film is in the collection
    through each Plex item that one of its paths matches. The collections
    argument maps the titles of the section to its collection entries.
    """

    key = section["key"]
    title = section.get("title")
    wanted = {by_path[path] for group in groups for path in group if path in by_path}
    unmatched = len([group for group in groups if not any(p in by_path for p in group)])

    collection = collections.get(name)
    if collection is None:
        if not wanted:
            return
        first = sorted(wanted)[:ADD_BATCH]
        created = plex_write(
            "POST",
            "/library/collections",
            {
                "type": 1,
                "title": name,
                "smart": 0,
                "sectionId": key,
                "uri": _uri(machine, first),
            },
        )
        collection = created["MediaContainer"]["Metadata"][0]
        collection_key = collection["ratingKey"]
        members = set(first)
        added = len(first)
        current_app.logger.info(f"Plex collection '{name}' created in '{title}'")
    else:
        collection_key = collection["ratingKey"]
        members = {
            entry["ratingKey"]
            for entry in _paged(f"/library/collections/{collection_key}/children")
        }
        added = 0

    to_add = sorted(wanted - members)
    added += len(to_add)
    for start in range(0, len(to_add), ADD_BATCH):
        try:
            plex_write(
                "PUT",
                f"/library/collections/{collection_key}/items",
                {"uri": _uri(machine, to_add[start : start + ADD_BATCH])},
            )
        except requests.HTTPError as error:
            if error.response is None or error.response.status_code != 400:
                raise

            # Plex refuses every add to a collection that lost its tag. It
            # keeps the collection item, but the item can hold no members.

            current_app.logger.warning(
                f"Plex collection '{name}' in '{title}' (ratingKey "
                f"{collection_key}) refuses new items. Its tag is probably "
                f"missing. Delete the collection in Plex, and the next sync "
                f"makes a new one"
            )
            return

    # A broken match makes the selected films look absent. Then a mirror
    # would empty the collection. Remove nothing in that case.

    to_remove = sorted(members - wanted)
    if groups and unmatched > len(groups) * MAX_UNMATCHED_FRACTION:
        current_app.logger.warning(
            f"Plex collection '{name}' in '{title}': {unmatched} of "
            f"{len(groups)} selected films have no Plex item. The sync "
            f"added films but removed none"
        )
        to_remove = []
    for member in to_remove:
        plex_write("DELETE", f"/library/collections/{collection_key}/items/{member}")

    if sort is not None and collection.get("collectionSort") != sort:
        plex_write(
            "PUT",
            f"/library/metadata/{collection_key}/prefs",
            {"collectionSort": sort},
        )

    current_app.logger.info(
        f"Plex collection '{name}' in '{title}': {len(wanted)} items, "
        f"{added} added, {len(to_remove)} removed"
    )


SYNC_TASK = "app.plex.plex_collections.sync_criterion_collection"
AFTER_SCAN_TASK = "app.plex.plex_collections.sync_criterion_after_scan"


def sync_criterion_collection():
    """Mirror the Criterion collections into each Plex movie library (a queue task).

    These are the main collection and 1 collection for each box
    set. A selected film with no Plex item can be a new file that Plex
    did not scan yet. Then 1 more sync follows the next scan."""

    with app.app_context():
        _sync_and_report(again=True)
        return True


def sync_criterion_after_scan(again=False):
    """Do the Criterion sync after a scan of Plex (a queue task).

    This task has a name of its own. Thus, a booked sync does not block
    the Run now button of the System page. The sync after an import sets
    again, because the folder scan of the import can fail. The sync after a
    full scan books no further sync. A film that Plex never finds must not
    keep the task in a loop."""

    with app.app_context():
        record_task_run(SYNC_TASK)
        _sync_and_report(again)
        return True


def _sync_and_report(again):
    """Sync the collections, and name the selected films with no Plex item.

    With again, such a film books 1 more sync after the next full scan."""

    absent = _sync_every_collection()
    if not absent:
        return
    booked = again and _book_sync("absent", AFTER_SCAN_DELAY)
    current_app.logger.info(
        _absent_text(absent)
        + (
            f"The sync runs again in {ANALYZE_RETRY_MINUTES} minutes, "
            f"after the next scan of Plex"
            if booked
            else "The nightly sync tries again"
        )
    )


def _absent_text(absent):
    """Return the log text that names the selected films with no Plex item."""

    names = ", ".join(f"'{name}'" for name in absent[:MAX_NAMED_FILMS])
    more = len(absent) - MAX_NAMED_FILMS
    if more > 0:
        names += f" and {more} more"
    return f"Plex has no item for {len(absent)} Criterion film(s): {names}. "


def _absent_films(plans, matched):
    """Return a file name for each planned film with no path in matched.

    matched holds the file paths of every movie library. A film that 1
    library has is not absent."""

    return sorted(
        {
            os.path.basename(min(group))
            for _, groups, _ in plans
            for group in groups
            if not group & matched
        }
    )


def _sync_every_collection():
    """Sync the collections. Return the file names of the films that Plex does not have.

    The list is empty when Plex did not answer for each library. Then the
    sync cannot know which films are absent."""

    if not (
        current_app.config.get("PLEX_URL") and current_app.config.get("PLEX_TOKEN")
    ):
        return []

    try:

        # The main collection: 1 group for each file. Each edition is
        # its own Plex item.

        plans = [
            (
                current_app.config["PLEX_CRITERION_COLLECTION"],
                [{path} for path in sorted(criterion_paths())],
                SORT_RELEASE,
            )
        ]
        qualifying = box_set_groups()
        for set_title, groups in sorted(qualifying.items()):
            plans.append((set_title, groups, SORT_RELEASE))
        redis = current_app.redis
        if qualifying:
            redis.sadd(SYNCED_SETS_KEY, *qualifying)
        # A set that the sync filled, and that has no plan now, is
        # retired. It shrank under BOX_SET_MIN_FILMS, or no
        # record names its title any more, after a corrected spelling.
        # It gets an empty plan for 1 run. An empty plan
        # empties a collection that exists. It makes no new one.
        retired = sorted(
            {
                name.decode() if isinstance(name, bytes) else name
                for name in redis.smembers(SYNCED_SETS_KEY)
            }
            - set(qualifying)
        )
        machine = plex_player._server_machine_id()
        sections = plex_get("/library/sections").get("MediaContainer", {})
    except Exception:
        current_app.logger.warning(traceback.format_exc())
        return []

    sections = [
        section
        for section in sections.get("Directory", []) or []
        if section.get("type") == "movie"
    ]
    failed = set() if sections else set(retired)
    matched = set()
    all_read = bool(sections)
    for section in sections:
        try:
            by_path = _items_by_path(section["key"])
            collections = {
                entry.get("title"): entry
                for entry in plex_get(f"/library/sections/{section['key']}/collections")
                .get("MediaContainer", {})
                .get("Metadata", [])
                or []
            }
        except Exception:
            current_app.logger.warning(traceback.format_exc())
            failed.update(retired)
            all_read = False
            continue
        matched.update(by_path)
        # The empty plans go first. If Plex takes 2 titles that differ
        # only by letter case as 1 collection, the plan of the new
        # spelling then fills it again.

        empties = [(name, [], SORT_RELEASE) for name in retired if name in collections]
        for name, groups, sort in empties + plans:
            try:
                _sync_collection(
                    section, collections, by_path, groups, name, machine, sort
                )
            except Exception:
                current_app.logger.warning(traceback.format_exc())
                failed.add(name)

    # An emptied set is no longer ours. A later collection of that
    # name is left alone. A failed section keeps the name for the
    # next run. A section with no collection of that name has
    # nothing to empty.

    emptied = [name for name in retired if name not in failed]
    if emptied:
        current_app.redis.srem(SYNCED_SETS_KEY, *emptied)
    return _absent_films(plans, matched) if all_read else []


def enqueue_criterion_sync():
    """Queue the sync now. A custom poster change can add or remove a film."""

    if not (
        current_app.config.get("PLEX_URL") and current_app.config.get("PLEX_TOKEN")
    ):
        return
    enqueue_task(SYNC_TASK)


def enqueue_criterion_sync_after_import(file_id):
    """Book a sync for the time after the folder scan of an import.

    Each import has a booking of its own. Thus, a later import does not
    move the sync of an earlier one."""

    return _book_sync(f"file-{file_id}", AFTER_IMPORT_DELAY, again=True)


def _book_sync(reason, delay, **kwargs):
    """Book a sync after a scan of Plex. Return True if it is booked.

    The reason is a part of the job id. A second booking with the same
    reason replaces the first one. This function never raises, because the
    work before it has already succeeded."""

    try:
        if not (
            current_app.config.get("PLEX_URL") and current_app.config.get("PLEX_TOKEN")
        ):
            return False
        enqueue_task(
            AFTER_SCAN_TASK,
            delay=delay,
            job_id=safe_job_id(f"criterion_sync:{reason}"),
            **kwargs,
        )
        return True
    except Exception:
        current_app.logger.warning(traceback.format_exc())
        return False
