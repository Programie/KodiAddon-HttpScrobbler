from __future__ import annotations

import datetime
import requests
import uuid
import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from pathlib import Path
from requests.auth import HTTPBasicAuth

from resources.lib.enums import EventType
from resources.lib.queue_processor import QueueProcessor
from resources.lib.thread_utils import Timer
from resources.lib.utils import jsonrpc_request, fix_unique_ids, show_message, log_message


class PlayerMonitor(xbmc.Player):
    def __init__(self) -> None:
        super().__init__()

        self.addon = xbmcaddon.Addon()

        profile_dir = Path(xbmcvfs.translatePath(self.addon.getAddonInfo("profile")))
        if not profile_dir.is_dir():
            profile_dir.mkdir()

        self.settings = None
        self.interval_timer = None
        self.queue_processor = QueueProcessor(profile_dir.joinpath("queue.db"))

        self.total_time = None
        self.current_time = None
        self.session_id = None

        self.video_info = {}

        self.load_settings()

        self.queue_processor.start()

    def load_settings(self) -> None:
        self.settings = self.addon.getSettings()

        self.queue_processor.http_worker.url = self.settings.getString("url")

        username = self.settings.getString("username")
        password = self.settings.getString("password")

        if username or password:
            self.queue_processor.http_worker.auth = HTTPBasicAuth(username, password)
        else:
            self.queue_processor.http_worker.auth = None

        self.queue_processor.queue_handler.settings.retry_unfinished_on_startup = self.settings.getBool("errorhandling.retry_unfinished_on_startup")
        self.queue_processor.queue_handler.settings.retry_failed_on_startup = self.settings.getBool("errorhandling.retry_failed_on_startup")
        self.queue_processor.queue_handler.settings.mark_events_as_skipped_on_stop = self.settings.getBool("errorhandling.mark_events_as_skipped_on_stop")

    def generate_session_id(self) -> None:
        self.session_id = str(uuid.uuid4())

    def build_payload(self, event_type: EventType, media_type_setting: str) -> dict | None:
        if not self.video_info:
            return None

        media_type = self.video_info.get("type")
        if media_type not in ("movie", "episode"):
            log_message(f"Ignoring media type '{media_type}'", xbmc.LOGDEBUG)
            return None

        try:
            if not self.settings.getBool(media_type_setting.format(media_type)):
                return None
        except TypeError:
            return None

        total_time = self.total_time
        current_time = self.current_time

        if total_time is not None:
            if total_time < 0:
                total_time = 0
            else:
                total_time = int(total_time)

        if current_time is not None:
            if current_time < 0:
                current_time = 0
            else:
                current_time = int(current_time)

        if total_time and current_time is not None:
            progress_percent = (current_time / total_time) * 100
        else:
            progress_percent = None

        full_data = {
            "timestamp": datetime.datetime.now().astimezone().isoformat(),
            "sessionId": self.session_id,
            "event": event_type.value,
            "dbId": self.video_info.get("id"),
            "title": self.video_info.get("label"),
            "mediaType": media_type,
            "year": self.video_info.get("year"),
            "uniqueIds": fix_unique_ids(self.video_info.get("uniqueid") or {}, media_type),
            "duration": total_time,
            "progress": {
                "time": current_time,
                "percent": progress_percent
            }
        }

        if media_type == "episode":
            full_data = {
                **full_data,
                "tvShowTitle": self.video_info.get("showtitle"),
                "season": self.video_info.get("season"),
                "episode": self.video_info.get("episode"),
                "firstAired": self.video_info.get("firstaired"),
                "tvShowUniqueIds": fix_unique_ids((self.video_info.get("tvshow") or {}).get("uniqueid") or {}, media_type)
            }
        elif full_data["mediaType"] == "movie":
            full_data = {
                **full_data,
                "premiered": self.video_info.get("premiered")
            }

        return full_data

    def send_request(self, event_type: EventType) -> None:
        if not self.settings.getBool("event.{}".format(event_type.value)):
            return

        json_data = self.build_payload(event_type, media_type_setting="mediatype.{}")
        if not json_data:
            return

        url = self.settings.getString("url")
        if not url:
            log_message("URL not configured!", level=xbmc.LOGERROR)
            show_message(self.addon.getLocalizedString(32022))
            return

        self.queue_processor.queue_handler.add_event(json_data)

        self.ask_and_submit_rating(event_type)

    def fetch_video_info(self) -> dict | None:
        try:
            video_info = (jsonrpc_request("Player.GetItem", {"playerid": 1, "properties": ["tvshowid", "showtitle", "season", "episode", "firstaired", "premiered", "year", "uniqueid"]}) or {}).get("item")
        except:
            video_info = None

        if not video_info or not isinstance(video_info, dict):
            return None

        if video_info.get("type") == "episode":
            video_info["tvshow"] = (jsonrpc_request("VideoLibrary.GetTVShowDetails", {"tvshowid": video_info.get("tvshowid"), "properties": ["uniqueid"]}) or {}).get("tvshowdetails")
        return video_info

    def ask_and_submit_rating(self, event_type: EventType):
        if event_type not in [EventType.STOP, EventType.END]:
            return

        if not self.settings.getBool("rating.event.{}".format(event_type.value)):
            return

        json_data = self.build_payload(event_type, media_type_setting="rating.mediatype.{}")
        if not json_data:
            return

        progress = json_data["progress"]["percent"]
        if progress is None or progress < self.settings.getInt("rating.min_percentage"):
            return

        url = self.settings.getString("rating.url")
        username = self.settings.getString("username")
        password = self.settings.getString("password")

        if not url:
            log_message("Rating URL not configured!", level=xbmc.LOGERROR)
            show_message(self.addon.getLocalizedString(32023))
            return

        rating = xbmcgui.Dialog().select(
            heading=self.addon.getLocalizedString(32029),
            list=[f"{rating} – {self.addon.getLocalizedString(32030 + rating)}" for rating in range(11)],
        )

        if rating < 0:
            log_message("Rating dialog aborted", xbmc.LOGDEBUG)
            return

        if username or password:
            auth = HTTPBasicAuth(username, password)
        else:
            auth = None

        json_data["rating"] = rating

        log_message(f"Sending data to URL {url}: {json_data}", level=xbmc.LOGINFO)

        try:
            response = requests.post(url=str(url), json=json_data, auth=auth, timeout=5)
            response.raise_for_status()
        except Exception as exception:
            log_message(f"Request failed for URL {url}: {exception}", level=xbmc.LOGERROR)

    def start_interval_timer(self) -> None:
        self.stop_interval_timer()
        self.interval_timer = Timer(self.settings.getInt("interval"), self.onInterval)
        self.interval_timer.start()

    def stop_interval_timer(self) -> None:
        if not self.interval_timer or not self.interval_timer.is_alive():
            return

        self.interval_timer.stop()

    def reset_time(self) -> None:
        self.total_time = None
        self.current_time = None

    def update_time(self) -> None:
        # Keep the last known values if the player is not playing anymore (i.e. while stopping).
        if not self.isPlaying():
            return

        try:
            total_time = self.getTotalTime()
            current_time = self.getTime()
        except RuntimeError:
            return

        self.total_time = total_time
        self.current_time = current_time

    def onAVStarted(self) -> None:
        self.video_info = self.fetch_video_info()

        self.generate_session_id()
        self.reset_time()
        self.update_time()
        self.send_request(EventType.START)
        self.start_interval_timer()

    def onAVChange(self) -> None:
        current_video_info = self.fetch_video_info()
        if self.video_info and current_video_info != self.video_info:
            # Video stream change we need to send a stop first
            self.send_request(EventType.STOP)
            self.stop_interval_timer()
            self.video_info = current_video_info  # Prevents multiple "stop" events.
            self.reset_time()
        self.update_time()

    def onPlayBackPaused(self) -> None:
        if not self.video_info:
            return

        self.update_time()
        self.send_request(EventType.PAUSE)
        self.stop_interval_timer()

    def onPlayBackResumed(self) -> None:
        if not self.video_info:
            return

        self.send_request(EventType.RESUME)
        self.start_interval_timer()

    def onPlayBackStopped(self) -> None:
        if not self.video_info:
            return

        self.send_request(EventType.STOP)
        self.video_info = None
        self.stop_interval_timer()

    def onPlayBackEnded(self) -> None:
        if not self.video_info:
            return

        # Force the progress to be 100%, not what the last interval update was.
        self.current_time = self.total_time

        self.send_request(EventType.END)
        self.video_info = None
        self.stop_interval_timer()

    def onPlayBackSeek(self, time: int, seekOffset: int) -> None:
        if not self.video_info:
            return

        self.update_time()
        self.send_request(EventType.SEEK)

    def onPlayBackSeekChapter(self, chapter: int) -> None:
        if not self.video_info:
            return

        self.update_time()
        self.send_request(EventType.SEEK)

    def onInterval(self) -> None:
        # The timer might fire while the player is already closing but before onPlayBackStopped is called.
        if not self.video_info or not self.isPlaying():
            return

        self.update_time()
        self.send_request(EventType.INTERVAL)

    def onAbortRequested(self) -> None:
        self.stop_interval_timer()
        self.queue_processor.stop()
        self.queue_processor.join()
