#!/usr/bin/env python3
# SPDX-License-Identifier: MIT

import os
import time
import requests
import threading
import logging
import watchdog.events
from watchdog.observers.polling import PollingObserver
from datetime import datetime
from dotenv import load_dotenv

load_dotenv()

# Configuration from environment
VERSION = "1.1.0"

jellyfin_api_key_file = os.getenv("JELLYFIN_API_KEY_FILE", "/run/secrets/jellyfin_api_key")
if os.path.isfile(jellyfin_api_key_file):
    with open(jellyfin_api_key_file, "r") as f:
        JELLYFIN_API_KEY = f.read().strip()
else:
    JELLYFIN_API_KEY = os.getenv("JELLYFIN_API_KEY", "")

JELLYFIN_URL = os.getenv("JELLYFIN_URL", "http://127.0.0.1:8096")
MEDIA_FOLDERS = os.getenv("MEDIA_FOLDERS", "/data")
WHOLE_LIBRARY_ONLY = os.getenv("WHOLE_LIBRARY_ONLY", "false").lower() == "true"
LOG_TO_FILE = os.getenv("LOG_TO_FILE", "false").lower() == "true"
LOG_TO_STDOUT = os.getenv("LOG_TO_STDOUT", "true").lower() == "true"
LOGFILE = os.getenv("LOGFILE", "/var/log/tidewatcher.log")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
DELAY_SECONDS = int(os.getenv("DELAY_SECONDS", 60))
POLL_TIMEOUT = int(os.getenv("POLL_TIMEOUT", 5))
DATE_FORMAT = os.getenv("DATE_FORMAT", "%d-%m-%Y %H:%M:%S")

default_filetypes = [
    "*.mkv", "*.mp4", "*.avi", "*.m4v", "*.mov", "*.ts", "*.vob", "*.webm",
    "*.mp3", "*.mp2", "*.ogg", "*.flac", "*.m4a", "*.srt", "*.sub",
    "*.ass", "*.idx", "*.smi"
]
filetypes = os.getenv("FILETYPES", "")
FILETYPES = filetypes.split(",") if filetypes else default_filetypes

ignored_files = os.getenv("IGNORED_FILES","")
IGNORED_FILES = ignored_files.split(",") if ignored_files else []

# State control
refresh_timer: threading.Timer = None
lock = threading.Lock()
pending_library_paths = {} # {library_id: set(paths)}

# Setup logging
def setup_logger():
    """
    Configures and returns a logger for the 'tidewatcher' application.

    The logger is set up with the log level specified by the global LOG_LEVEL variable.
    Log messages are formatted using the global DATE_FORMAT variable.
    Depending on the global flags LOG_TO_STDOUT and LOG_TO_FILE, log messages are sent to stdout and/or a file specified by LOGFILE.

    Returns:
        logging.Logger: Configured logger instance for 'tidewatcher'.
    """
    logger = logging.getLogger("tidewatcher")
    logger.setLevel(getattr(logging, LOG_LEVEL))
    formatter = logging.Formatter('%(asctime)s %(levelname)s: %(message)s', datefmt=DATE_FORMAT)

    if LOG_TO_STDOUT:
        ch = logging.StreamHandler()
        ch.setFormatter(formatter)
        logger.addHandler(ch)

    if LOG_TO_FILE:
        fh = logging.FileHandler(LOGFILE)
        fh.setFormatter(formatter)
        logger.addHandler(fh)
    return logger

logger = setup_logger()

def get_headers():
    """
    Generate HTTP headers required for authenticating requests to the Jellyfin API.

    Returns:
        dict: A dictionary containing the 'Authorization' header with the Jellyfin API token and client information.
    """
    return {"Authorization": f'MediaBrowser Token="{JELLYFIN_API_KEY}", Client="tidewatcher {VERSION}"'}

def is_scan_running():
    """
    Checks if the "Scan Media Library" scheduled task is currently running on the Jellyfin server.

    Returns:
        bool: True if the "Scan Media Library" task is running, False otherwise.
    """
    response = requests.get(f"{JELLYFIN_URL}/ScheduledTasks", headers=get_headers(), timeout=10)
    if response.status_code == 200:
        for task in response.json():
            if task.get("Name") == "Scan Media Library" and task.get("State") == "Running":
                return True
    return False

def send_refresh_request(library_mapping=None):
    """
    Sends a refresh request to the Jellyfin server, if no scan is currently running.

    Globals:
        refresh_timer: Resets the refresh timer to None within a thread-safe lock.

    Exceptions:
        Logs any exceptions encountered during the API request.

    Returns:
        None
    """
    global refresh_timer
    
    logger.debug("Library refresh request starting")

    with lock:
        refresh_timer = None
        paths_by_library = {
            library_id: set(paths)
            for library_id, paths in pending_library_paths.items()
        }
        pending_library_paths.clear()

    try:
        if is_scan_running():
            with lock:
                for library_id, paths in paths_by_library.items():
                    pending_library_paths.setdefault(library_id, set()).update(paths)
            queue_refresh("Library refresh already in progress", {}, library_mapping)
            return

        if WHOLE_LIBRARY_ONLY:
            response = requests.post(
                f"{JELLYFIN_URL.rstrip('/')}/Library/Refresh",
                headers=get_headers(),
                timeout=10,
            )

            if response.status_code == 204:
                logger.info("Whole-library refresh triggered successfully.")
            else:
                logger.error(
                    f"Failed to refresh whole library: "
                    f"{response.status_code} {response.text}"
                )
            return

        if not paths_by_library:
            logger.debug("No matching library IDs to refresh")
            return

        name_by_id = {
            library["id"]: library["name"]
            for libraries in library_mapping.values()
            for library in libraries
            if library.get("id")
        }

        for library_id, paths in paths_by_library.items():
            url = f"{JELLYFIN_URL.rstrip('/')}/Items/{library_id}/Refresh"
            params = {
                "Recursive": "true",
                "ImageRefreshMode": "Default",
                "MetadataRefreshMode": "Default",
                "ReplaceAllImages": "false",
                "ReplaceAllMetadata": "false",
            }
            response = requests.post(url, headers=get_headers(), params=params, timeout=10)
            library_name = name_by_id.get(library_id, library_id)
            affected_paths = ", ".join(sorted(paths))

            if response.status_code == 204:
                logger.info(
                    f"Refresh triggered for library {library_name} "
                    f"for {affected_paths}"
                )
            else:
                logger.error(
                    f"Failed to refresh library {library_name} for {affected_paths}: "
                    f"{response.status_code} {response.text}"
                )
    except Exception as e:
        logger.error(f"Jellyfin API connection failed: {e}")

def library_ids_for_path(path, library_mapping):
    """Return IDs for libraries whose locations contain this path."""
    path = os.path.realpath(path)
    matching_ids = set()
    for folder, libraries in library_mapping.items():
        folder_path = os.path.realpath(folder)
        try:
            if os.path.commonpath([path, folder_path]) == folder_path:
                matching_ids.update(
                    library["id"] for library in libraries if library.get("id")
                )
        except ValueError:
            # For example, paths on different Windows drives.
            continue
    return matching_ids

def get_library_mapping(media_folders):
    """
    Return {configured_folder: [{"id": ..., "name": ...}, ...]} for
    configured folders that match Jellyfin virtual-folder locations.
    """
    response = requests.get(
        f"{JELLYFIN_URL.rstrip('/')}/Library/VirtualFolders",
        headers=get_headers(),
        timeout=10,
    )
    response.raise_for_status()

    def normalize(path):
        return os.path.normcase(os.path.realpath(os.path.expanduser(path)))

    # Keep the configured spelling as the mapping key, but normalize for matching.
    configured = {
        folder: normalize(folder)
        for folder in media_folders
    }

    mapping = {folder: [] for folder in media_folders}

    for library in response.json():
        library_info = {
            "id": library.get("ItemId"),
            "name": library.get("Name"),
        }

        for location in library.get("Locations", []):
            normalized_location = normalize(location)

            for folder, normalized_folder in configured.items():
                if normalized_folder == normalized_location:
                    mapping[folder].append(library_info)

    return mapping

def queue_refresh(event:str, affected_by_library, library_mapping=None):
    """
    Schedules a refresh request to be sent after a predefined delay.

    If a refresh is already scheduled and pending, logs the remaining time and does not reschedule.
    Otherwise, starts a new timer to send the refresh request after DELAY_SECONDS.

    Args:
        event (str): The name or description of the event triggering the refresh.

    Logs:
        - Debug message if a refresh is already scheduled.
        - Info message with the scheduled refresh time.
    """
    global refresh_timer

    with lock:
        for library_id, paths in affected_by_library.items():
            pending_library_paths.setdefault(library_id, set()).update(paths)
        if refresh_timer and refresh_timer.is_alive():
            remaining = int(refresh_timer.interval - (time.time() - refresh_timer.start_time))
            logger.debug(f"Refresh already scheduled in {remaining} seconds")
            return
        next_time = time.time() + DELAY_SECONDS
        refresh_timer = threading.Timer(DELAY_SECONDS, send_refresh_request, args=(library_mapping,))
        refresh_timer.start_time = time.time()
        refresh_timer.start()
    logger.info(f"{event} Refresh scheduled at {datetime.fromtimestamp(next_time).strftime(DATE_FORMAT)}")

class Handler(watchdog.events.PatternMatchingEventHandler):
    """
    Handler class for monitoring file system events using watchdog.

    This class extends PatternMatchingEventHandler to handle specific file events
    such as creation, deletion, and movement of files matching specified patterns.

    Methods:
        __init__(): Initializes the handler with file type patterns and ignored files.
        on_created(event): Handles file creation events and triggers a refresh.
        on_deleted(event): Handles file deletion events and triggers a refresh.
        on_moved(event): Handles file movement events and triggers a refresh.
    """
    def __init__(self, library_mapping):
        super().__init__(patterns=FILETYPES, ignore_patterns=IGNORED_FILES,
                         ignore_directories=False, case_sensitive=False)
        self.library_mapping = library_mapping

    def queue_path_refresh(self, description, *paths):
        logger.debug(f"Trying a queue_path_refresh for {description}, paths {paths}")

        if WHOLE_LIBRARY_ONLY:
            queue_refresh(description, {}, None)
            return

        affected_by_library = {}
        for path in paths:
            file_path = os.path.realpath(path)
            for folder, libraries in self.library_mapping.items():
                folder_path = os.path.realpath(folder)
                try:
                    is_inside = (
                        os.path.commonpath([file_path, folder_path]) == folder_path
                    )
                except ValueError:
                    # For example, paths on different Windows drives.
                    is_inside = False
                if is_inside:
                    for library in libraries:
                        library_id = library.get("id")
                        if library_id:
                            affected_by_library.setdefault(library_id, set()).add(path)
        queue_refresh(description, affected_by_library, self.library_mapping)

    def on_created(self, event):
        self.queue_path_refresh(f"File created: {event.src_path}", event.src_path)

    def on_deleted(self, event):
        self.queue_path_refresh(f"File removed: {event.src_path}", event.src_path)

    def on_moved(self, event):
        self.queue_path_refresh(f"File moved: {event.src_path} → {event.dest_path}", event.src_path, event.dest_path)

def main():
    """
    Main entry point of the program.
    Starts the observer and monitors changes in the media folder.
    """
    folders = [folder for folder in MEDIA_FOLDERS.split(":") if folder]
    library_mapping = None
    if not WHOLE_LIBRARY_ONLY:
        library_mapping = get_library_mapping(folders)
    logger.info(f"tidewatcher {VERSION} started. Watching {MEDIA_FOLDERS}")
    logger.debug(f"JELLYFIN_URL={JELLYFIN_URL}")
    logger.debug(f"LOG_LEVEL={LOG_LEVEL}, LOG_TO_STDOUT={LOG_TO_STDOUT}, LOG_TO_FILE={LOG_TO_FILE}, LOGFILE={LOGFILE}, DELAY_SECONDS={DELAY_SECONDS}, POLL_TIMEOUT={POLL_TIMEOUT}, DATE_FORMAT={DATE_FORMAT}")
    logger.debug(f"Watching for file types: {FILETYPES}\n ignoring: {IGNORED_FILES}")

    observers = []
    try:
        for folder in folders:
            if library_mapping is not None:
                libraries = library_mapping[folder]
                if not libraries:
                    logger.warning(f"No Jellyfin library found for {folder}")
                else:
                    logger.info(f"{folder} maps to {libraries}")
            observer = PollingObserver(timeout=POLL_TIMEOUT)
            observer.schedule(Handler(library_mapping), path=folder, recursive=True)
            observer.start()
            observers.append(observer)
            logger.info(f"Watching {folder}")

        while True:
            time.sleep(1)

    except KeyboardInterrupt:
        logger.info("Shutting down...")

    finally:
        for observer in observers:
            observer.stop()
            observer.join()

if __name__ == "__main__":
    main()
