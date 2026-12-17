"""Test the Criterion collection sync into Plex (#281).

The sync selects the files with the rule of the criterion_collection
view. It mirrors them into a collection in each Plex movie library. It
matches the films to the Plex items by the file path.
"""

from urllib.parse import unquote

from tests.factories import make_movie, make_movie_file

LIBRARY = "/lib"
NAME = "Criterion Collection Films"


class FakePlex:
    """Fake Plex sections, items, and collections. Records each write."""

    def __init__(self, sections):
        # The shape of sections: {key: (type, title, {ratingKey: file path})}
        self.sections = sections
        # The shape of collections: {section key: {title: [ratingKey, members]}}
        self.collections = {}
        self.writes = []
        self.next_key = 9000
        # The collectionSort value of each collection ratingKey (#282).
        self.sorts = {}

    def get(self, path, params=None):
        params = params or {}
        if path == "/library/sections":
            return {
                "MediaContainer": {
                    "Directory": [
                        {"key": key, "type": kind, "title": title}
                        for key, (kind, title, _) in self.sections.items()
                    ]
                }
            }
        parts = path.split("/")
        if path.endswith("/all"):
            items = [
                {"ratingKey": rk, "Media": [{"Part": [{"file": file}]}]}
                for rk, file in self.sections[parts[3]][2].items()
            ]
            return self._page(items, params)
        if path.endswith("/collections"):
            return {
                "MediaContainer": {
                    "Metadata": [
                        {
                            "title": title,
                            "ratingKey": rk,
                            "collectionSort": self.sorts.get(rk),
                        }
                        for title, (rk, _) in self.collections.get(parts[3], {}).items()
                    ]
                }
            }
        if path.endswith("/children"):
            members = self._members(parts[3])
            return self._page([{"ratingKey": rk} for rk in sorted(members)], params)
        raise AssertionError(f"unexpected GET {path}")

    def _page(self, items, params):
        start = params.get("X-Plex-Container-Start", 0)
        size = params.get("X-Plex-Container-Size", len(items))
        return {
            "MediaContainer": {
                "totalSize": len(items),
                "Metadata": items[start : start + size],
            }
        }

    def _members(self, collection_key):
        for by_title in self.collections.values():
            for rk, members in by_title.values():
                if rk == collection_key:
                    return members
        raise AssertionError(f"no collection {collection_key}")

    def request(self, method, path, params=None):
        params = params or {}
        self.writes.append((method, path))
        keys = []
        if "uri" in params:
            keys = unquote(params["uri"]).rsplit("/", 1)[1].split(",")
        if method == "POST" and path == "/library/collections":
            self.next_key += 1
            rk = str(self.next_key)
            self.collections.setdefault(params["sectionId"], {})[params["title"]] = [
                rk,
                set(keys),
            ]
            return {"MediaContainer": {"Metadata": [{"ratingKey": rk}]}}
        parts = path.split("/")
        if method == "PUT" and path.endswith("/items"):
            self._members(parts[3]).update(keys)
            return {}
        if method == "PUT" and path.endswith("/prefs"):
            self.sorts[parts[3]] = params["collectionSort"]
            return {}
        if method == "DELETE":
            self._members(parts[3]).discard(parts[5])
            return {}
        raise AssertionError(f"unexpected {method} {path}")


def _setup(app, monkeypatch, sections):
    import app.plex.plex_collections as plex_collections
    import app.playback.plex_player as plex_player

    fake = FakePlex(sections)
    monkeypatch.setitem(app.config, "PLEX_URL", "http://plex.test")
    monkeypatch.setitem(app.config, "PLEX_TOKEN", "token")
    monkeypatch.setitem(app.config, "LIBRARY_DIR", LIBRARY)
    monkeypatch.setitem(app.config, "PLEX_CRITERION_COLLECTION", NAME)
    monkeypatch.setattr(plex_collections, "plex_get", fake.get)
    monkeypatch.setattr(plex_collections, "plex_write", fake.request)
    monkeypatch.setattr(plex_player, "_server_machine_id", lambda: "machine")
    return plex_collections, fake


def _path(file):
    return f"{LIBRARY}/{file.file_path}"


def _library(app):
    """Make 1 film that the rule selects and 4 that it does not select."""

    from app import db

    with app.app_context():
        ran = make_movie("Ran", 1985, criterion_spine_number=1, custom_poster="p.jpg")
        selected = make_movie_file(ran, "Bluray-1080p")
        extra = make_movie_file(ran, "Bluray-1080p", "Featurettes")

        # The best copy is digital. A DVD copy below it does not count.
        digital = make_movie(
            "Ikiru", 1952, criterion_spine_number=2, custom_poster="p.jpg"
        )
        web = make_movie_file(digital, "WEBDL-1080p")
        make_movie_file(digital, "DVD")

        # No custom poster.
        plain = make_movie("Kagemusha", 1980, criterion_spine_number=3)
        no_poster = make_movie_file(plain, "Bluray-1080p")

        # 2 films of a box set that share 1 spine.
        set_a = make_movie(
            "Olympia 1", 1938, criterion_spine_number=4, custom_poster="p"
        )
        set_b = make_movie(
            "Olympia 2", 1938, criterion_spine_number=4, custom_poster="p"
        )
        boxed = make_movie_file(set_a, "Bluray-1080p")
        make_movie_file(set_b, "Bluray-1080p")
        db.session.commit()
        return {
            "selected": _path(selected),
            "extra": _path(extra),
            "web": _path(web),
            "no_poster": _path(no_poster),
            "boxed": _path(boxed),
        }


def test_the_rule_matches_the_view(app, monkeypatch):
    """Only the physical best copy of a unique spine with a poster qualifies."""

    paths = _library(app)
    import app.plex.plex_collections as plex_collections

    monkeypatch.setitem(app.config, "LIBRARY_DIR", LIBRARY)
    with app.app_context():
        assert plex_collections.criterion_paths() == {paths["selected"]}


def test_a_catalog_record_with_no_files_makes_no_box_set(app, monkeypatch):
    """A record with no files does not make a box set of a spine (#696).

    The Wikidata list makes a catalog record for each member of a set. A
    record with the spine of an owned film and no files kept that film
    out of the main collection. 2 owned films with 1 spine stay out."""

    import app.plex.plex_collections as plex_collections
    from app import db

    paths = _library(app)
    with app.app_context():
        owned = make_movie(
            "War and Peace", 1966, criterion_spine_number=983, custom_poster="p.jpg"
        )
        kept = make_movie_file(owned, "Bluray-1080p")
        make_movie(
            "War and Peace, Part I: Andrei Bolkonsky",
            1965,
            criterion_spine_number=983,
            criterion_set_title="War and Peace",
        )

        # A set title alone does not keep a film out (#472)

        titled = make_movie(
            "Infernal Affairs",
            2002,
            criterion_spine_number=1159,
            criterion_set_title="The Infernal Affairs Trilogy",
            custom_poster="p.jpg",
        )
        also_kept = make_movie_file(titled, "Bluray-1080p")
        make_movie("Infernal Affairs II", 2003, criterion_spine_number=1159)
        db.session.commit()
        kept = {_path(kept), _path(also_kept)}

    monkeypatch.setitem(app.config, "LIBRARY_DIR", LIBRARY)
    with app.app_context():
        assert plex_collections.criterion_paths() == {paths["selected"], *kept}


def test_a_film_with_no_disc_copy_makes_no_box_set(app, monkeypatch):
    """Only a film that a box-set collection can hold makes a box set of a spine.

    box_set_groups takes a film with a main feature on physical media.
    A film with a digital copy or with extras only is in no set. Thus,
    it does not keep the other film of its spine out of the main
    collection."""

    import app.plex.plex_collections as plex_collections
    from app import db

    paths = _library(app)
    with app.app_context():
        on_disc = make_movie(
            "Monterey Pop", 1968, criterion_spine_number=167, custom_poster="p.jpg"
        )
        kept = _path(make_movie_file(on_disc, "Bluray-1080p"))
        digital = make_movie("Jimi Plays Monterey", 1986, criterion_spine_number=167)
        make_movie_file(digital, "WEBDL-1080p")
        extras = make_movie("Shake! Otis at Monterey", 1987, criterion_spine_number=167)
        make_movie_file(extras, "Bluray-1080p", "Featurettes")
        db.session.commit()

    monkeypatch.setitem(app.config, "LIBRARY_DIR", LIBRARY)
    with app.app_context():
        assert plex_collections.criterion_paths() == {paths["selected"], kept}


def test_sync_creates_fills_and_trims_each_movie_library(app, monkeypatch):
    """The collection mirrors the rule in every movie library.

    It is created where it is missing. A member that the rule does not
    select is removed. A show library is not touched."""

    paths = _library(app)
    plex_collections, fake = _setup(
        app,
        monkeypatch,
        {
            "5": ("movie", "Movies", {"11": paths["selected"], "12": paths["web"]}),
            "7": (
                "movie",
                "Movies (4K)",
                {"21": paths["selected"], "22": paths["boxed"]},
            ),
            "4": ("show", "TV Shows", {}),
        },
    )
    fake.collections["5"] = {NAME: ["500", {"12"}]}

    assert plex_collections.sync_criterion_collection() is True

    assert fake.collections["5"][NAME][1] == {"11"}
    rk, members = fake.collections["7"][NAME]
    assert members == {"21"}
    assert ("DELETE", "/library/collections/500/items/12") in fake.writes
    assert "4" not in fake.collections

    # A second run changes nothing.

    fake.writes.clear()
    assert plex_collections.sync_criterion_collection() is True
    assert fake.writes == []


def test_sync_removes_nothing_when_the_match_is_broken(app, monkeypatch):
    """A selected file with no Plex item can mean a broken match.

    Then the sync adds what it can, and it removes nothing."""

    paths = _library(app)
    plex_collections, fake = _setup(
        app, monkeypatch, {"5": ("movie", "Movies", {"12": paths["web"]})}
    )
    fake.collections["5"] = {NAME: ["500", {"12"}]}

    assert plex_collections.sync_criterion_collection() is True
    assert fake.collections["5"][NAME][1] == {"12"}
    assert not [w for w in fake.writes if w[0] == "DELETE"]


def test_sync_does_nothing_without_plex(app, monkeypatch):
    import app.plex.plex_collections as plex_collections

    monkeypatch.setitem(app.config, "PLEX_URL", None)
    assert plex_collections.sync_criterion_collection() is True


def test_enqueue_needs_plex(app, monkeypatch):
    """A poster change queues the sync only when Plex is configured."""

    import app.plex.plex_collections as plex_collections

    with app.app_context():
        monkeypatch.setitem(app.config, "PLEX_URL", None)
        plex_collections.enqueue_criterion_sync()
        assert len(app.maintenance_queue) == 0

        monkeypatch.setitem(app.config, "PLEX_URL", "http://plex.test")
        monkeypatch.setitem(app.config, "PLEX_TOKEN", "token")
        plex_collections.enqueue_criterion_sync()
        assert len(app.maintenance_queue) == 1
        app.maintenance_queue.empty()


def test_sync_explains_a_collection_that_refuses_items(app, monkeypatch, caplog):
    """A collection without its tag answers 400 to each add.

    The sync logs how to fix it. It removes nothing from that collection,
    and it continues with the other libraries."""

    import requests

    paths = _library(app)
    plex_collections, fake = _setup(
        app,
        monkeypatch,
        {
            "5": ("movie", "Movies", {"11": paths["selected"], "12": paths["web"]}),
            "7": ("movie", "Movies (4K)", {"21": paths["selected"]}),
        },
    )
    fake.collections["5"] = {NAME: ["500", {"12"}]}
    real_request = fake.request

    def refuse(method, path, params=None):
        if method == "PUT" and path == "/library/collections/500/items":
            response = requests.Response()
            response.status_code = 400
            raise requests.HTTPError("400 Client Error", response=response)
        return real_request(method, path, params)

    monkeypatch.setattr(plex_collections, "plex_write", refuse)
    with caplog.at_level("WARNING"):
        assert plex_collections.sync_criterion_collection() is True

    assert "(ratingKey 500) refuses new items" in caplog.text
    assert fake.collections["5"][NAME][1] == {"12"}
    assert fake.collections["7"][NAME][1] == {"21"}


def _box_sets(app):
    """Make 1 box set with 3 films, and 2 sets that get no collection."""

    from app import db

    with app.app_context():
        both = make_movie("Olympia Part One", 1938, criterion_set_title="Olympia Films")
        # The disc copy of this film is gone from the disk. Plex has the
        # digital copy.
        disc = make_movie_file(both, "DVD", plex_title="Olympia Part One (1938) disc")
        web = make_movie_file(both, "WEBDL-1080p")
        second = make_movie(
            "Olympia Part Two", 1938, criterion_set_title="Olympia Films"
        )
        bluray = make_movie_file(second, "Bluray-1080p")

        # A digital-only film of the set is not in the collection.
        digital = make_movie(
            "Olympia Outtakes", 1938, criterion_set_title="Olympia Films"
        )
        digital_only = make_movie_file(digital, "WEBRip-1080p")

        # A set with 1 film on disc gets no collection.
        alone = make_movie("Solo", 1950, criterion_set_title="Lonely Set")
        lonely = make_movie_file(alone, "Bluray-1080p")
        db.session.commit()
        return {
            "disc": _path(disc),
            "web": _path(web),
            "bluray": _path(bluray),
            "digital_only": _path(digital_only),
            "lonely": _path(lonely),
        }


def test_box_set_rule(app, monkeypatch):
    """A set film needs any main-feature file on disc. A set needs 2 films."""

    import app.plex.plex_collections as plex_collections

    paths = _box_sets(app)
    monkeypatch.setitem(app.config, "LIBRARY_DIR", LIBRARY)
    with app.app_context():
        groups = plex_collections.box_set_groups()
    assert set(groups) == {"Olympia Films"}
    assert sorted(sorted(group) for group in groups["Olympia Films"]) == sorted(
        [sorted([paths["disc"], paths["web"]]), [paths["bluray"]]]
    )


def test_equal_set_titles_are_1_box_set(app, monkeypatch):
    """Set titles that MariaDB compares as equal are 1 set (#697).

    The test database compares the titles exactly. Thus, the grouping
    rule is in Python."""

    import app.plex.plex_collections as plex_collections
    from app import db
    from app.models import Movie

    with app.app_context():
        upper = make_movie("Set Film A", 1960, criterion_set_title="Set")
        lower = make_movie("Set Film B", 1961, criterion_set_title="set ")
        first = make_movie_file(upper, "Bluray-1080p")
        second = make_movie_file(lower, "Bluray-1080p")
        db.session.commit()
        assert Movie.query.filter(Movie.criterion_set_title == "Set").count() == 1
        expected = sorted([[_path(first)], [_path(second)]])

    monkeypatch.setitem(app.config, "LIBRARY_DIR", LIBRARY)
    with app.app_context():
        groups = plex_collections.box_set_groups()
    assert set(groups) == {"Set"}
    assert sorted(sorted(group) for group in groups["Set"]) == expected


def test_box_set_collection_mirrors_and_sorts_by_release(app, monkeypatch):
    """The set collection matches a film through its digital copy.

    It removes a stale member, and it sorts by release date. A second
    run writes nothing."""

    paths = _box_sets(app)
    plex_collections, fake = _setup(
        app,
        monkeypatch,
        {
            "5": (
                "movie",
                "Movies",
                {
                    "31": paths["web"],
                    "32": paths["bluray"],
                    "33": paths["digital_only"],
                    "34": paths["lonely"],
                },
            ),
        },
    )
    fake.collections["5"] = {"Olympia Films": ["600", {"33"}]}

    assert plex_collections.sync_criterion_collection() is True
    assert fake.collections["5"]["Olympia Films"][1] == {"31", "32"}
    assert fake.sorts["600"] == "0"
    assert "Lonely Set" not in fake.collections["5"]
    assert NAME not in fake.collections["5"]

    fake.writes.clear()
    assert plex_collections.sync_criterion_collection() is True
    assert fake.writes == []


def _editions(app):
    """Make 2 Criterion films with editions, also in 1 box set (#284)."""

    from app import db

    with app.app_context():
        jour = make_movie(
            "Jour de fete",
            1949,
            criterion_spine_number=10,
            custom_poster="p.jpg",
            criterion_set_title="Tati Set",
        )
        plain = make_movie_file(jour, "Bluray-1080p")
        re_edit = make_movie_file(
            jour,
            "Bluray-1080p",
            plex_title="Jour de fete (1949) {edition-1964 Re-Edit}",
            edition="1964 Re-Edit",
        )

        # This film exists only as editions. The first edition by name stays.
        only = make_movie(
            "Playtime",
            1967,
            criterion_spine_number=11,
            custom_poster="p.jpg",
            criterion_set_title="Tati Set",
        )
        cut_a = make_movie_file(
            only,
            "Bluray-1080p",
            plex_title="Playtime (1967) {edition-A Cut}",
            edition="A Cut",
        )
        cut_b = make_movie_file(
            only,
            "Bluray-1080p",
            plex_title="Playtime (1967) {edition-B Cut}",
            edition="B Cut",
        )
        db.session.commit()
        return {
            "plain": _path(plain),
            "re_edit": _path(re_edit),
            "cut_a": _path(cut_a),
            "cut_b": _path(cut_b),
        }


def test_main_collection_takes_1_version_and_sets_take_all(app, monkeypatch):
    """The main collection takes 1 version of each film (#284).

    The version with no edition wins. Else the first edition by name. A
    box set takes every edition of its films (#286)."""

    import app.plex.plex_collections as plex_collections

    paths = _editions(app)
    monkeypatch.setitem(app.config, "LIBRARY_DIR", LIBRARY)
    with app.app_context():
        assert plex_collections.criterion_paths() == {paths["plain"], paths["cut_a"]}
        groups = plex_collections.box_set_groups()["Tati Set"]
    assert sorted(sorted(group) for group in groups) == sorted(
        [
            sorted([paths["plain"], paths["re_edit"]]),
            sorted([paths["cut_a"], paths["cut_b"]]),
        ]
    )


def test_sync_removes_edition_items(app, monkeypatch):
    """An edition item leaves the main collection (#284), not a set (#286)."""

    paths = _editions(app)
    plex_collections, fake = _setup(
        app,
        monkeypatch,
        {
            "5": (
                "movie",
                "Movies",
                {
                    "41": paths["plain"],
                    "42": paths["re_edit"],
                    "43": paths["cut_a"],
                    "44": paths["cut_b"],
                },
            ),
        },
    )
    fake.collections["5"] = {NAME: ["700", {"41", "42", "43", "44"}]}

    assert plex_collections.sync_criterion_collection() is True
    assert fake.collections["5"][NAME][1] == {"41", "43"}
    assert fake.collections["5"]["Tati Set"][1] == {"41", "42", "43", "44"}


def test_main_collection_sorts_by_release(app, monkeypatch):
    """The main collection goes back from custom order to release date.

    It sorted by spine number before (#285). A second run writes nothing."""

    from app import db

    with app.app_context():
        late = make_movie(
            "Paper Moon", 1973, criterion_spine_number=1241, custom_poster="p"
        )
        early = make_movie(
            "Seven Samurai", 1954, criterion_spine_number=2, custom_poster="p"
        )
        late_file = make_movie_file(late, "Bluray-1080p")
        early_file = make_movie_file(early, "Bluray-1080p")
        db.session.commit()
        paths = {"late": _path(late_file), "early": _path(early_file)}

    plex_collections, fake = _setup(
        app,
        monkeypatch,
        {"5": ("movie", "Movies", {"90": paths["late"], "10": paths["early"]})},
    )
    fake.collections["5"] = {NAME: ["800", {"10", "90"}]}
    fake.sorts["800"] = "2"

    assert plex_collections.sync_criterion_collection() is True
    assert fake.sorts["800"] == "0"
    assert not [path for _, path in fake.writes if path.endswith("/move")]

    fake.writes.clear()
    assert plex_collections.sync_criterion_collection() is True
    assert fake.writes == []


def test_a_set_that_shrank_under_the_minimum_empties_its_collection(app, monkeypatch):
    """A set with 1 film left loses its Plex members (#544).

    It never entered the plans. Thus, its collection kept every former
    member. The sync makes no collection for a small set."""

    paths = _box_sets(app)
    plex_collections, fake = _setup(
        app,
        monkeypatch,
        {"5": ("movie", "Movies", {"31": paths["web"], "34": paths["lonely"]})},
    )
    fake.collections["5"] = {"Lonely Set": ["700", {"34", "35"}]}

    # The sync filled the set while it had 2 films (#558).
    app.redis.sadd(plex_collections.SYNCED_SETS_KEY, "Lonely Set")

    assert plex_collections.sync_criterion_collection() is True
    assert fake.collections["5"]["Lonely Set"][1] == set()
    assert not app.redis.sismember(plex_collections.SYNCED_SETS_KEY, "Lonely Set")
    assert app.redis.sismember(plex_collections.SYNCED_SETS_KEY, "Olympia Films")


def test_a_hand_made_collection_named_like_a_small_set_stays(app, monkeypatch):
    """The sync never filled this set. Its collection is not ours (#558).

    Before, every set title counted. A hand-made Plex collection with the
    name of a single-film set was emptied every night."""

    paths = _box_sets(app)
    plex_collections, fake = _setup(
        app,
        monkeypatch,
        {"5": ("movie", "Movies", {"31": paths["web"], "34": paths["lonely"]})},
    )
    fake.collections["5"] = {"Lonely Set": ["700", {"34", "35"}]}
    app.redis.delete(plex_collections.SYNCED_SETS_KEY)

    assert plex_collections.sync_criterion_collection() is True
    assert fake.collections["5"]["Lonely Set"][1] == {"34", "35"}


def test_a_set_title_that_no_record_names_empties_its_collection(app, monkeypatch):
    """A synced set title that no record names gets an empty plan (#702).

    The sync filled the collection, so it is ours. A hand-made collection
    whose name was never in the record keeps its items (#558)."""

    paths = _box_sets(app)
    plex_collections, fake = _setup(
        app,
        monkeypatch,
        {"5": ("movie", "Movies", {"31": paths["web"], "34": paths["lonely"]})},
    )
    fake.collections["5"] = {
        "Old Set Name": ["700", {"34", "35"}],
        "Favourites": ["701", {"31", "34"}],
    }
    app.redis.sadd(plex_collections.SYNCED_SETS_KEY, "Old Set Name")

    assert plex_collections.sync_criterion_collection() is True
    assert fake.collections["5"]["Old Set Name"][1] == set()
    assert fake.collections["5"]["Favourites"][1] == {"31", "34"}
    assert not app.redis.sismember(plex_collections.SYNCED_SETS_KEY, "Old Set Name")
    assert app.redis.sismember(plex_collections.SYNCED_SETS_KEY, "Olympia Films")


def _synced_members(app, plex_collections):
    """Return the set titles in the record of the synced sets."""

    return {
        name.decode() if isinstance(name, bytes) else name
        for name in app.redis.smembers(plex_collections.SYNCED_SETS_KEY)
    }


def test_a_corrected_set_title_moves_the_films_to_1_collection(app, monkeypatch):
    """The old spelling of a corrected set loses its films (#702).

    Before, the old collection kept every film, and each film of the set
    was in 2 collections."""

    from app import db
    from app.criterion.criterion_catalog import record_set_title
    from app.models import Movie

    paths = _box_sets(app)
    plex_collections, fake = _setup(
        app,
        monkeypatch,
        {"5": ("movie", "Movies", {"31": paths["web"], "32": paths["bluray"]})},
    )
    app.redis.delete(plex_collections.SYNCED_SETS_KEY)
    assert plex_collections.sync_criterion_collection() is True
    assert fake.collections["5"]["Olympia Films"][1] == {"31", "32"}

    with app.app_context():
        movie = Movie.query.filter_by(title="Olympia Part Two").one()
        record_set_title(movie, "Olympia films")
        db.session.commit()

    assert plex_collections.sync_criterion_collection() is True
    assert fake.collections["5"]["Olympia Films"][1] == set()
    assert fake.collections["5"]["Olympia films"][1] == {"31", "32"}
    assert _synced_members(app, plex_collections) == {"Olympia films"}


def test_a_failed_section_keeps_the_stale_title_for_the_next_run(app, monkeypatch):
    """A stale title leaves the record only after each section emptied it (#702)."""

    paths = _box_sets(app)
    plex_collections, fake = _setup(
        app,
        monkeypatch,
        {
            "5": ("movie", "Movies", {"31": paths["web"]}),
            "6": ("movie", "Movies 4K", {"61": paths["bluray"]}),
        },
    )
    fake.collections["5"] = {"Old Set Name": ["700", {"31"}]}
    fake.collections["6"] = {"Old Set Name": ["701", {"61"}]}
    app.redis.delete(plex_collections.SYNCED_SETS_KEY)
    app.redis.sadd(plex_collections.SYNCED_SETS_KEY, "Old Set Name")

    def get(path, params=None):
        if path == "/library/sections/6/collections":
            raise RuntimeError("Plex section 6 is down")
        return fake.get(path, params)

    monkeypatch.setattr(plex_collections, "plex_get", get)
    assert plex_collections.sync_criterion_collection() is True
    assert fake.collections["5"]["Old Set Name"][1] == set()
    assert fake.collections["6"]["Old Set Name"][1] == {"61"}
    assert "Old Set Name" in _synced_members(app, plex_collections)

    monkeypatch.setattr(plex_collections, "plex_get", fake.get)
    assert plex_collections.sync_criterion_collection() is True
    assert fake.collections["6"]["Old Set Name"][1] == set()
    assert "Old Set Name" not in _synced_members(app, plex_collections)


def _booked_after_scan(app):
    """Return {job id: scheduled time in UTC} of each booked sync after a scan."""

    from datetime import timezone

    from rq.registry import ScheduledJobRegistry

    registry = ScheduledJobRegistry(queue=app.maintenance_queue)
    booked = {}
    for job_id in registry.get_job_ids():
        job = app.maintenance_queue.fetch_job(job_id)
        if job and job.func_name.endswith(".sync_criterion_after_scan"):
            when = registry.get_scheduled_time(job_id)
            booked[job_id] = when.replace(tzinfo=timezone.utc)
    return booked


def test_a_film_that_plex_did_not_scan_gets_a_second_sync(app, monkeypatch, caplog):
    """The sync of a new file can run before the library scan of Plex.

    It names the film and books 1 sync for the time after the scan. That
    sync adds the film. The booking does not block the Run now button."""

    from datetime import datetime, timedelta, timezone

    from app.tasks import live_task_job

    paths = _library(app)
    old_copy = paths["selected"].replace("Bluray-1080p", "WEBDL-1080p")
    plex_collections, fake = _setup(
        app, monkeypatch, {"5": ("movie", "Movies", {"11": old_copy})}
    )
    caplog.set_level("INFO")
    assert plex_collections.sync_criterion_collection() is True
    assert "5" not in fake.collections
    name = paths["selected"].rsplit("/", 1)[1]
    assert f"Plex has no item for 1 Criterion film(s): '{name}'" in caplog.text

    with app.app_context():
        booked = _booked_after_scan(app)
        assert len(booked) == 1
        due = next(iter(booked.values()))
        assert due > datetime.now(timezone.utc) + timedelta(minutes=18)
        assert live_task_job(plex_collections.SYNC_TASK) is None

    # A second sync before the scan keeps 1 booking.

    assert plex_collections.sync_criterion_collection() is True
    with app.app_context():
        assert len(_booked_after_scan(app)) == 1

    # The scan gives Plex the new file.

    fake.sections["5"][2]["11"] = paths["selected"]
    assert plex_collections.sync_criterion_after_scan() is True
    assert fake.collections["5"][NAME][1] == {"11"}


def test_the_sync_after_a_scan_books_no_further_sync(app, monkeypatch, caplog):
    """A film that Plex never finds does not keep the task in a loop."""

    paths = _library(app)
    plex_collections, _ = _setup(
        app, monkeypatch, {"5": ("movie", "Movies", {"12": paths["web"]})}
    )
    caplog.set_level("INFO")
    assert plex_collections.sync_criterion_after_scan() is True
    assert "The nightly sync tries again" in caplog.text
    with app.app_context():
        assert _booked_after_scan(app) == {}


def test_the_sync_after_an_import_books_1_more_sync(app, monkeypatch):
    """The folder scan of an import can fail. The next full scan finds the file."""

    paths = _library(app)
    plex_collections, _ = _setup(
        app, monkeypatch, {"5": ("movie", "Movies", {"12": paths["web"]})}
    )
    assert plex_collections.sync_criterion_after_scan(again=True) is True
    with app.app_context():
        assert list(_booked_after_scan(app)) == ["criterion_sync_absent"]


def test_a_film_that_1_library_has_is_not_absent(app, monkeypatch, caplog):
    """A second movie library without the film books no sync."""

    paths = _library(app)
    plex_collections, _ = _setup(
        app,
        monkeypatch,
        {
            "5": ("movie", "Movies", {"11": paths["selected"]}),
            "7": ("movie", "Movies (4K)", {"22": paths["web"]}),
        },
    )
    caplog.set_level("INFO")
    assert plex_collections.sync_criterion_collection() is True
    assert "Plex has no item" not in caplog.text
    with app.app_context():
        assert _booked_after_scan(app) == {}


def test_a_library_that_does_not_answer_names_no_absent_film(app, monkeypatch, caplog):
    """The sync cannot know what an unread library holds."""

    paths = _library(app)
    plex_collections, fake = _setup(
        app, monkeypatch, {"5": ("movie", "Movies", {"11": paths["selected"]})}
    )

    def broken(key):
        raise OSError("Plex is away")

    monkeypatch.setattr(plex_collections, "_items_by_path", broken)
    caplog.set_level("INFO")
    assert plex_collections.sync_criterion_collection() is True
    assert "Plex has no item" not in caplog.text
    with app.app_context():
        assert _booked_after_scan(app) == {}
