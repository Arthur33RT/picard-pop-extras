"""MusicBrainz Picard 3 adapter for Pop Extras."""

import json
from pathlib import Path
from urllib.parse import urlsplit

from PyQt6.QtCore import QStandardPaths, QTimer
from PyQt6.QtWidgets import QCheckBox, QHBoxLayout, QLabel, QSpinBox, QVBoxLayout
from picard.plugin3.api import OptionsPage

from .core import MAPPER_FIELDS, PopExtrasProjector
from .external_links import OWNED_TAGS as BRIDGE_TAGS, project_external_links
from .retrieval import EntityBroker, INCLUDES, ReleaseCrawl


PLUGIN_NAME = "MusicBrainz Pop Extras"
TASK_ID = "focused_retrieval"
OPT_ENABLED = "enabled"
OPT_PERSIST = "persist_tags"
OPT_EXTERNAL_LINKS = "external_links"
OPT_LOCAL_ACCEL = "local_mirror_acceleration"
OPT_LOCAL_CONCURRENCY = "local_mirror_concurrency"
OPT_LOCAL_DELAY_MS = "local_mirror_delay_ms"

DEFAULTS = {
    OPT_ENABLED: True,
    OPT_PERSIST: True,
    OPT_EXTERNAL_LINKS: True,
    OPT_LOCAL_ACCEL: False,
    OPT_LOCAL_CONCURRENCY: 8,
    OPT_LOCAL_DELAY_MS: 10,
}
DEFAULT_CONCURRENCY = 4
POP_TAGS = frozenset(name.casefold() for name in MAPPER_FIELDS)
_ACTIVE = False
_PENDING = {}
_RATECONTROL_ORIGINALS = {}
BROKERS = {}


def _setting(api, name):
    try:
        return api.plugin_config[name]
    except (KeyError, TypeError):
        return DEFAULTS[name]


def _bounded_setting(api, name, minimum, maximum):
    try:
        value = int(_setting(api, name))
    except (TypeError, ValueError):
        value = int(DEFAULTS[name])
    return max(minimum, min(maximum, value))


def _loopback_hostkey(server):
    """Return Picard's rate-control key only for a true loopback URL."""
    try:
        parsed = urlsplit(server)
        host = (parsed.hostname or "").rstrip(".").casefold()
        ipv4 = host.split(".")
        ipv4_loopback = (
            len(ipv4) == 4
            and ipv4[0] == "127"
            and all(part.isdigit() and 0 <= int(part) <= 255 for part in ipv4)
        )
        if host not in {"localhost", "::1", "0:0:0:0:0:0:0:1"} and not ipv4_loopback:
            return None
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return host, port
    except (ValueError, AttributeError):
        return None


def _restore_ratecontrol(hostkey, ratecontrol):
    original = _RATECONTROL_ORIGINALS.pop(hostkey, None)
    if original is None:
        return
    minimum, delay, window = original
    ratecontrol.REQUEST_DELAY_MINIMUM[hostkey] = minimum
    ratecontrol.REQUEST_DELAY[hostkey] = delay
    ratecontrol.CONGESTION_WINDOW_SIZE[hostkey] = window


def _restore_all_ratecontrol():
    try:
        from picard.webservice import ratecontrol
    except ImportError:
        _RATECONTROL_ORIGINALS.clear()
        return
    for hostkey in list(_RATECONTROL_ORIGINALS):
        _restore_ratecontrol(hostkey, ratecontrol)


def _network_profile(api, server):
    """Apply the opt-in loopback profile; isolate Picard's internal API here."""
    concurrency = _bounded_setting(api, OPT_LOCAL_CONCURRENCY, 1, 32)
    delay_ms = _bounded_setting(api, OPT_LOCAL_DELAY_MS, 0, 1000)
    hostkey = _loopback_hostkey(server)
    requested = bool(_setting(api, OPT_LOCAL_ACCEL))
    if not hostkey:
        if requested:
            api.logger.warning(
                "%s: local-mirror acceleration ignored for non-loopback server %r",
                PLUGIN_NAME,
                server,
            )
        return False, DEFAULT_CONCURRENCY, None
    if not requested and hostkey not in _RATECONTROL_ORIGINALS:
        return False, DEFAULT_CONCURRENCY, None
    try:
        from picard.webservice import ratecontrol

        required = (
            "REQUEST_DELAY_MINIMUM",
            "REQUEST_DELAY",
            "CONGESTION_WINDOW_SIZE",
            "set_minimum_delay",
        )
        if not all(hasattr(ratecontrol, name) for name in required):
            raise AttributeError("Picard rate-control API is incomplete")
        if not requested:
            _restore_ratecontrol(hostkey, ratecontrol)
            return False, DEFAULT_CONCURRENCY, None
        if hostkey not in _RATECONTROL_ORIGINALS:
            _RATECONTROL_ORIGINALS[hostkey] = (
                ratecontrol.REQUEST_DELAY_MINIMUM.get(hostkey, 1000),
                ratecontrol.REQUEST_DELAY.get(hostkey, 1000),
                ratecontrol.CONGESTION_WINDOW_SIZE.get(hostkey, 1.0),
            )
        ratecontrol.set_minimum_delay(hostkey, delay_ms)
        ratecontrol.REQUEST_DELAY[hostkey] = delay_ms
        ratecontrol.CONGESTION_WINDOW_SIZE[hostkey] = float(concurrency)
        return True, concurrency, delay_ms
    except (ImportError, AttributeError, TypeError, ValueError) as error:
        api.logger.warning(
            "%s: unable to apply local-mirror acceleration: %s", PLUGIN_NAME, error
        )
        return False, DEFAULT_CONCURRENCY, None


def _node_get(node, key):
    try:
        return node[key]
    except (KeyError, TypeError):
        return None


def _first(metadata, key):
    value = metadata.get(key)
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def _broker(api, server, concurrency):
    cache_root = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.CacheLocation
    )
    folder = Path(cache_root) / "pop_extras" / "v0.1" if cache_root else None
    mb_api = api.mb_api
    key = server, folder, id(mb_api), concurrency
    if key not in BROKERS:
        def fetch(entity, mbid, callback):
            def received(document, http, error):
                message = None
                if error:
                    message = http.errorString() if hasattr(http, "errorString") else str(error)
                callback(document, message)

            try:
                mb_api.get(
                    f"/{entity}/{mbid}",
                    received,
                    unencoded_queryargs={"inc": "+".join(INCLUDES[entity]), "fmt": "json"},
                    parse_response_type="json",
                    mblogin=False,
                    priority=False,
                )
            except Exception as error:
                callback(None, str(error) or type(error).__name__)

        BROKERS[key] = EntityBroker(server, folder, fetch, concurrency=concurrency)
    return BROKERS[key]


def _set_status(metadata, status):
    metadata["~pop_extras_plugin_status"] = status


def process_album(api, album, metadata, release_node):
    """Hold the album load while the focused Pop Extras crawl runs."""
    album_key = id(album)
    if previous := _PENDING.get(album_key):
        previous(resume=False)
    album._pop_extras_projector = None
    album._pop_extras_links = {}
    album._pop_extras_status = "disabled"
    if not _ACTIVE or not _setting(api, OPT_ENABLED):
        return

    release_id = _node_get(release_node, "id") or album.id
    base_url = api.mb_api.base_url
    server = base_url.toString() if hasattr(base_url, "toString") else str(base_url)
    accelerated, concurrency, delay_ms = _network_profile(api, server)
    broker = _broker(api, server, concurrency)
    api.add_album_task(
        album, TASK_ID, "Retrieving Pop Extras metadata", timeout=30.0, blocking=True
    )
    album._pop_extras_status = "loading"
    crawl = None

    def current():
        return api.tagger.albums.get(album.id) is album

    def finish(resume=True):
        if _PENDING.get(album_key) is not finish:
            return
        del _PENDING[album_key]
        if crawl is not None:
            crawl.done = True
            crawl.queue.clear()
        if not current():
            return
        api.complete_album_task(album, TASK_ID)
        # Picard 3.0 may be waiting for this task after its own requests finish.
        if resume and not album.loaded:
            album._finalize_loading(None)

    def completed(semantic, errors):
        if _PENDING.get(album_key) is not finish:
            return
        try:
            if not _ACTIVE or not current() or not _setting(api, OPT_ENABLED):
                album._pop_extras_status = "disabled"
                return
            status = "failed" if not semantic else "partial" if errors else "complete"
            if status == "complete":
                projector = PopExtrasProjector(semantic, crawl.release)
                links = project_external_links(crawl.release, crawl.groups.values())
                album._pop_extras_links = links
                album._pop_extras_projector = projector
            album._pop_extras_status = status
            _set_status(metadata, "retrieval:" + status)
            diagnostics = crawl.diagnostics() if crawl is not None else {}
            diagnostics.update(
                local_mirror_acceleration=accelerated, request_delay_ms=delay_ms
            )
            api.logger.info(
                "%s: %s retrieval %s (%d errors) %s",
                PLUGIN_NAME, release_id, status, len(errors),
                json.dumps(diagnostics, sort_keys=True),
            )
            for error in errors:
                api.logger.warning("%s: %s", PLUGIN_NAME, error)
            if status == "complete":
                _refresh_tracks(api, album)
        except Exception:
            album._pop_extras_status = "failed"
            _set_status(metadata, "retrieval:failed")
            api.logger.exception("%s: unable to finalize retrieval", PLUGIN_NAME)
        finally:
            finish()

    def start():
        nonlocal crawl
        if _PENDING.get(album_key) is not finish:
            return
        if not current() or not _setting(api, OPT_ENABLED):
            finish()
            return
        try:
            crawl = ReleaseCrawl(release_id, broker, completed, concurrency=concurrency)
            crawl.start()
        except Exception as error:
            completed(None, [{"error": str(error)}])

    _PENDING[album_key] = finish
    # Warm-cache retrieval can complete synchronously. Let Picard leave its
    # metadata processor before a completion tries to resume album loading.
    QTimer.singleShot(0, start)


def _write_owned(metadata, values, owned, persist):
    normalized = {name.casefold(): value for name, value in values.items()}
    for name in owned:
        hidden = "~" + name
        if hidden in metadata:
            del metadata[hidden]
        if persist and name not in normalized:
            # Picard records deletions even for fields present only on disk.
            del metadata[name]
    for name, value in normalized.items():
        metadata[name if persist else "~" + name] = value


def process_track(api, track, metadata, track_node=None, release_node=None):
    if not _ACTIVE or not _setting(api, OPT_ENABLED):
        return
    album = track.album
    status = getattr(album, "_pop_extras_status", "not_started")
    projector = getattr(album, "_pop_extras_projector", None)
    if status != "complete" or projector is None:
        _set_status(metadata, "retrieval:" + status)
        return

    release_id = (
        _node_get(release_node, "id") or _first(metadata, "musicbrainz_albumid") or album.id
    )
    if release_id != projector.release_id:
        _set_status(metadata, "release_mismatch")
        return
    release_track_id = _node_get(track_node, "id") or _first(metadata, "musicbrainz_releasetrackid")
    recording_id = (
        _node_get(_node_get(track_node, "recording"), "id")
        or _first(metadata, "musicbrainz_recordingid")
        or _first(metadata, "musicbrainz_trackid")
        or getattr(track, "id", None)
    )
    fields, match_status = projector.project_track(release_track_id, recording_id)
    if fields:
        persist = _setting(api, OPT_PERSIST)
        _write_owned(metadata, fields, POP_TAGS, persist)
        if _setting(api, OPT_EXTERNAL_LINKS):
            _write_owned(metadata, album._pop_extras_links, BRIDGE_TAGS, persist)
        _set_status(metadata, "projected:" + match_status)
    else:
        _set_status(metadata, "track:" + match_status)


def process_file_added(api, track, file):
    process_track(api, track, file.metadata)
    file.update()


def _refresh_tracks(api, album):
    # After a timeout Picard may have built tracks before retrieval completed.
    # During a reload, album.tracks can still belong to the previous load.
    if not album.loaded:
        return
    for track in album.tracks:
        process_track(api, track, track.metadata)
        for file in track.files:
            process_file_added(api, track, file)
        track.update()


class PopExtrasOptionsPage(OptionsPage):
    NAME = "pop_extras"
    TITLE = PLUGIN_NAME
    PARENT = "plugins"

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        self.enabled = QCheckBox("Enable Pop Extras retrieval")
        self.persist = QCheckBox("Write Pop Extras fields to files")
        self.links = QCheckBox("Write Discogs and AllMusic links from MusicBrainz")
        self.accelerate = QCheckBox("Accelerate retrieval for a loopback MusicBrainz mirror")
        for checkbox in (self.enabled, self.persist, self.links, self.accelerate):
            layout.addWidget(checkbox)
        row = QHBoxLayout()
        self.concurrency = QSpinBox()
        self.concurrency.setRange(1, 32)
        self.delay = QSpinBox()
        self.delay.setRange(0, 1000)
        row.addWidget(QLabel("Local concurrency"))
        row.addWidget(self.concurrency)
        row.addWidget(QLabel("Delay between requests (ms)"))
        row.addWidget(self.delay)
        layout.addLayout(row)
        note = QLabel(
            "Use one Discogs and AllMusic link writer at a time. "
            "Acceleration applies only to loopback servers."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch(1)

    def load(self):
        self.enabled.setChecked(_setting(self.api, OPT_ENABLED))
        self.persist.setChecked(_setting(self.api, OPT_PERSIST))
        self.links.setChecked(_setting(self.api, OPT_EXTERNAL_LINKS))
        self.accelerate.setChecked(_setting(self.api, OPT_LOCAL_ACCEL))
        self.concurrency.setValue(_setting(self.api, OPT_LOCAL_CONCURRENCY))
        self.delay.setValue(_setting(self.api, OPT_LOCAL_DELAY_MS))

    def save(self):
        config = self.api.plugin_config
        config[OPT_ENABLED] = self.enabled.isChecked()
        config[OPT_PERSIST] = self.persist.isChecked()
        config[OPT_EXTERNAL_LINKS] = self.links.isChecked()
        config[OPT_LOCAL_ACCEL] = self.accelerate.isChecked()
        config[OPT_LOCAL_CONCURRENCY] = self.concurrency.value()
        config[OPT_LOCAL_DELAY_MS] = self.delay.value()
        if not config[OPT_LOCAL_ACCEL]:
            _restore_all_ratecontrol()


def enable(api):
    global _ACTIVE
    _ACTIVE = True
    bounds = {OPT_LOCAL_CONCURRENCY: (1, 32), OPT_LOCAL_DELAY_MS: (0, 1000)}
    for name, default in DEFAULTS.items():
        kwargs = {"bounds": bounds[name]} if name in bounds else {}
        api.plugin_config.register_option(name, default, **kwargs)
    api.register_album_metadata_processor(process_album, priority=-100)
    api.register_track_metadata_processor(process_track, priority=-100)
    api.register_file_post_addition_to_track_processor(process_file_added, priority=-100)
    api.register_options_page(PopExtrasOptionsPage)
    api.logger.info("%s %s enabled", PLUGIN_NAME, api.get_plugin_version())


def disable():
    global _ACTIVE
    _ACTIVE = False
    for finish in list(_PENDING.values()):
        finish()
    _restore_all_ratecontrol()
    BROKERS.clear()
