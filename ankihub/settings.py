"""Code for the config of the add-on. This file also defines paths to files and directories used by the add-on
as well as some constants and code for setting up the profile folder and logger.
"""

import dataclasses
import gzip
import json
import logging
import os
import platform
import re
import socket
import sys
import threading
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import Enum
from json import JSONDecodeError
from logging.handlers import RotatingFileHandler
from pathlib import Path
from shutil import copyfile, move, rmtree
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

import aqt
import requests
import structlog
from anki import buildinfo
from anki.decks import DeckId
from anki.utils import is_win, point_version
from aqt.utils import askUser, showInfo
from mashumaro import field_options
from mashumaro.mixins.json import DataClassJSONMixin
from structlog.processors import CallsiteParameter
from structlog.typing import Processor

from . import LOGGER
from .ankihub_client import (
    ANKIHUB_DATETIME_FORMAT_STR,
    DEFAULT_ANKIWEB_URL,
    DEFAULT_API_URL,
    DEFAULT_APP_URL,
    DEFAULT_INTERCOM_APP_ID,
    DEFAULT_S3_BUCKET_URL,
    STAGING_API_URL,
    STAGING_APP_URL,
    STAGING_INTERCOM_APP_ID,
    STAGING_S3_BUCKET_URL,
    DeckExtension,
)
from .ankihub_client.models import Deck, UserDeckRelation
from .main.deck_options import get_fsrs_version
from .private_config_migrations import migrate_private_config
from .product_metrics_client import DEFAULT_PRODUCT_METRICS_URL, STAGING_PRODUCT_METRICS_URL
from .public_config_migrations import migrate_public_config

ADDON_PATH = Path(__file__).parent.absolute()

ANKIHUB_DB_FILENAME = "ankihub.db"
PRIVATE_CONFIG_FILENAME = ".private_config.json"

# the id of the Anki profile is saved under this key in Anki's profile config
# (profile configs are stored by Anki in prefs21.db in the anki base directory)
PROFILE_ID_FIELD_NAME = "ankihub_id"

TAG_FOR_INSTRUCTION_NOTES = "AnkiHub_Instructions"

TAG_STARTER_NOTES = "#AK_Other::Card_Features::Starter_Cards"

ENABLE_FSRS_LAST_REMINDER_DATE_KEY = "ankihub_enable_fsrs_last_reminder_date"

# Only used for configuring the logger, a structlog logger is used for logging.
STD_LOGGER = logging.getLogger("ankihub")

# Log processors which are used for logs originating from structlog and logging.
SHARED_LOG_PROCESSORS: List[Processor] = [
    structlog.stdlib.filter_by_level,
    structlog.stdlib.add_log_level,
    structlog.stdlib.PositionalArgumentsFormatter(),
    structlog.processors.CallsiteParameterAdder(
        parameters=[
            CallsiteParameter.THREAD,
            CallsiteParameter.MODULE,
            CallsiteParameter.FUNC_NAME,
        ]
    ),
    structlog.processors.TimeStamper(fmt="iso"),
    structlog.processors.StackInfoRenderer(),
    structlog.processors.format_exc_info,
    structlog.processors.UnicodeDecoder(),
]

FSRS_PARAMETERS_BACKUP_KEY = "ankihub_fsrs_parameters_backup"


FSRS_LAST_OPTIMIZATION_REMINDER_DATE_KEY = "ankihub_fsrs_last_optimization_reminder_date"


def _serialize_datetime(x: datetime) -> str:
    return x.strftime(ANKIHUB_DATETIME_FORMAT_STR) if x else ""


def _deserialize_datetime(x: str) -> Optional[datetime]:
    return datetime.strptime(x, ANKIHUB_DATETIME_FORMAT_STR) if x else None


class SuspendNewCardsOfExistingNotes(Enum):
    ALWAYS = "Always"
    NEVER = "Never"
    IF_SIBLINGS_SUSPENDED = "If siblings are suspended"


class BehaviorOnRemoteNoteDeleted(Enum):
    """What to do with the local note in Anki when it's deleted on AnkiHub."""

    DELETE_IF_NO_REVIEWS = "Delete if no reviews"
    NEVER_DELETE = "Never"


@dataclass
class DeckConfig(DataClassJSONMixin):
    anki_id: DeckId
    name: str
    behavior_on_remote_note_deleted: Optional[BehaviorOnRemoteNoteDeleted] = None
    user_relation: UserDeckRelation = UserDeckRelation.SUBSCRIBER
    latest_update: Optional[datetime] = dataclasses.field(
        metadata=field_options(
            serialize=_serialize_datetime,
            deserialize=_deserialize_datetime,
        ),
        default=None,
    )
    latest_media_update: Optional[datetime] = dataclasses.field(
        metadata=field_options(
            serialize=_serialize_datetime,
            deserialize=_deserialize_datetime,
        ),
        default=None,
    )
    download_full_deck_on_next_sync: bool = False
    subdecks_enabled: bool = False  # whether deck is organized into subdecks by the add-on
    suspend_new_cards_of_new_notes: bool = False
    suspend_new_cards_of_existing_notes: SuspendNewCardsOfExistingNotes = (
        SuspendNewCardsOfExistingNotes.IF_SIBLINGS_SUSPENDED
    )
    has_note_embeddings: bool = False
    auto_protect_fields_when_edited: bool = True
    globally_protected_fields: Dict[int, List[str]] = dataclasses.field(default_factory=dict)
    # Per-note-type record of fields the user explicitly deselected in the Suggest dialog.
    # Storing deselected (rather than selected) means a field edited for the first time
    # defaults to checked, while a field the user previously unchecked stays unchecked.
    last_deselected_fields_per_note_type: Dict[int, List[str]] = dataclasses.field(default_factory=dict)

    @staticmethod
    def suspend_new_cards_of_new_notes_default(ah_did: uuid.UUID) -> bool:
        result = ah_did == config.anking_deck_id
        return result

    @staticmethod
    def suspend_new_cards_of_existing_notes_default() -> SuspendNewCardsOfExistingNotes:
        return SuspendNewCardsOfExistingNotes.IF_SIBLINGS_SUSPENDED


@dataclass
class DeckExtensionConfig(DataClassJSONMixin):
    ah_did: uuid.UUID
    owner_id: int
    name: str
    tag_group_name: str
    description: str
    latest_update: Optional[datetime] = dataclasses.field(
        metadata=field_options(
            serialize=_serialize_datetime,
            deserialize=_deserialize_datetime,
        ),
        default=None,
    )


class BlockExamSubdeckOrigin(Enum):
    """How the block exam subdeck config was created.

    Note: The subdeck itself may have existed before being configured as a block exam subdeck.
    This tracks where the block exam configuration originated from.
    """

    SMART_SEARCH = "smart_search"
    DECK_CONTEXT_MENU = "deck_context_menu"


class ActionSource(Enum):
    """Source of user actions for telemetry logging."""

    SMART_SEARCH = "smart_search"
    DECK_CONTEXT_MENU = "deck_context_menu"
    DUE_DATE_REMINDER_DIRECT = "due_date_reminder.direct"  # Action in reminder dialog itself
    DUE_DATE_REMINDER_PICKER = "due_date_reminder.picker"  # Action in picker opened from reminder


@dataclass
class BlockExamSubdeckConfig(DataClassJSONMixin):
    subdeck_id: DeckId
    due_date: Optional[str] = None  # YYYY-MM-DD format
    config_origin: Optional[BlockExamSubdeckOrigin] = None


@dataclass
class UIConfig(DataClassJSONMixin):
    # whether the trees in the browser sidebar are expanded or collapsed
    ankihub_tree_expanded: bool = True
    updated_today_tree_expanded: bool = False


@dataclasses.dataclass
class PrivateConfig(DataClassJSONMixin):
    decks: Dict[uuid.UUID, DeckConfig] = dataclasses.field(default_factory=dict)
    deck_extensions: Dict[int, DeckExtensionConfig] = dataclasses.field(default_factory=dict)
    ui: UIConfig = dataclasses.field(default_factory=UIConfig)
    # used to determine which migrations to apply
    api_version_on_last_sync: Optional[float] = None
    # the collection's schema modification time after an AnkiHub sync that triggers a full AnkiWeb sync.
    # used to determine whether to skip the full sync dialog
    # and choose "Upload" for the user automatically on next sync.
    schema_to_do_full_upload_for_once: Optional[int] = None
    last_sent_summary_date: Optional[date] = None
    show_enable_fsrs_reminder: Optional[bool] = True
    feature_flags: dict = field(default_factory=dict)
    user_details: dict = field(default_factory=dict)
    # App URL the current token/user_details were issued for. Used to detect
    # staging↔production switches so we do not reuse credentials across servers.
    auth_app_url: Optional[str] = None
    block_exams_subdecks: List[BlockExamSubdeckConfig] = field(default_factory=list)
    onboarding_tutorial_pending: bool = False
    onboarding_tutorial_show_on_sync: bool = True
    step_deck_tutorial_pending: bool = False
    # Show Step Deck tutorial next time the user opens the deck
    show_step_deck_tutorial: bool = False


class _Config:
    def __init__(self):
        # self.public_config is editable by the user using a built-in Anki feature.
        self.public_config: Optional[Dict[str, Any]] = None
        self._private_config: Optional[PrivateConfig] = None
        self._private_config_path: Optional[Path] = None
        self.token_change_hook: List[Callable[[], None]] = []
        self.app_url: Optional[str] = None
        self.s3_bucket_url: Optional[str] = None
        self.anking_deck_id: Optional[uuid.UUID] = None
        self.intro_deck_id: Optional[uuid.UUID] = None
        self.intercom_app_id: str = ""

    def setup_public_config_and_other_settings(self):
        migrate_public_config()
        self.load_public_config()

        build_config = _get_build_config()

        if build_config.get("use_staging") or self.public_config.get("use_staging"):
            self.app_url = STAGING_APP_URL
            self.api_url = STAGING_API_URL
            self.s3_bucket_url = STAGING_S3_BUCKET_URL
            self.product_metrics_url = STAGING_PRODUCT_METRICS_URL
            self.intercom_app_id = STAGING_INTERCOM_APP_ID
            self.anking_deck_id = uuid.UUID(
                self.public_config.get("staging_anking_deck_id") or "dfe7f548-f66e-4277-932b-c7a63db3223a"
            )
            self.intro_deck_id = uuid.UUID("9289bb71-7977-4141-a9c7-643f9e32f572")
        else:
            self.app_url = DEFAULT_APP_URL
            self.api_url = DEFAULT_API_URL
            self.s3_bucket_url = DEFAULT_S3_BUCKET_URL
            self.product_metrics_url = DEFAULT_PRODUCT_METRICS_URL
            self.intercom_app_id = DEFAULT_INTERCOM_APP_ID
            self.anking_deck_id = uuid.UUID("e77aedfe-a636-40e2-8169-2fce2673187e")
            self.intro_deck_id = uuid.UUID("2fb041b2-1c29-4a81-a51a-31ee822984c8")

        # There's no staging website for AnkiWeb yet
        self.ankiweb_url = DEFAULT_ANKIWEB_URL

        # Priority chain for app_url (lowest to highest):
        # staging/prod (above) < user config (non-null) < build_config.json < env var
        if override_url := (
            os.getenv("ANKIHUB_APP_URL") or build_config.get("app_url") or self.public_config.get("app_url")
        ):
            override_url = override_url.rstrip("/")
            self.app_url = override_url
            self.api_url = f"{override_url}/api"

        if product_metrics_url := os.getenv("PRODUCT_METRICS_URL"):
            self.product_metrics_url = product_metrics_url

        if s3_url_from_env_var := os.getenv("S3_BUCKET_URL"):
            self.s3_bucket_url = s3_url_from_env_var

        if anking_deck_id_from_env_var := os.getenv("ANKING_DECK_ID"):
            self.anking_deck_id = uuid.UUID(anking_deck_id_from_env_var)

        if intro_deck_id := os.getenv("INTRO_DECK_ID"):
            self.intro_deck_id = uuid.UUID(intro_deck_id)

        if override_url := os.getenv("ANKIWEB_URL"):
            override_url = override_url.rstrip("/")
            self.ankiweb_url = override_url

    def ankihub_server(self) -> str:
        """Returns which AnkiHub server the client is configured to connect to.

        Returns:
            "production" if connecting to production server
            "staging" if connecting to staging server
            "custom" for any other URL (e.g., local development)
        """
        if self.app_url == STAGING_APP_URL:
            return "staging"
        elif self.app_url == DEFAULT_APP_URL:
            return "production"
        else:
            return "custom"

    def setup_private_config(self):
        # requires the profile setup to be completed unlike self.setup_pbulic_config
        self._private_config_path = private_config_path()
        if not self._private_config_path.exists():
            self._private_config = PrivateConfig()
        else:
            try:
                self._private_config = self._load_private_config()
            except JSONDecodeError:
                # TODO Instead of overwriting, query AnkiHub for config values.
                LOGGER.exception("Failed to load private config. Overwriting it.")
                self._private_config = PrivateConfig()

        self._invalidate_auth_if_server_changed()
        self._update_private_config()

    def _invalidate_auth_if_server_changed(self) -> None:
        """Clear credentials when the configured AnkiHub server no longer matches auth.

        Tokens and cached /users/me data are not valid across staging and production.
        Reusing them would boot Intercom (and other features) with the wrong identity.
        """
        if not self.is_logged_in():
            return

        auth_app_url = self._private_config.auth_app_url
        if auth_app_url is None:
            # Upgrade path: stamp the current server without signing out.
            self._private_config.auth_app_url = self.app_url
            LOGGER.info("Backfilled auth_app_url for existing login.", auth_app_url=self.app_url)
            return

        if auth_app_url == self.app_url:
            return

        LOGGER.info(
            "signed_out_because_ankihub_server_changed",
            previous_app_url=auth_app_url,
            current_app_url=self.app_url,
        )
        # Clear token without firing token_change_hook yet — profile hooks may not
        # be fully wired during setup_private_config. Caller persists via _update_private_config.
        aqt.mw.pm.profile["thirdPartyAnkiHubToken"] = ""
        self._private_config.user_details = {}
        self._private_config.feature_flags = {}
        self._private_config.auth_app_url = None

    def _load_private_config(self) -> PrivateConfig:
        with open(self._private_config_path) as f:
            private_config_dict = json.load(f)

        try:
            migrate_private_config(private_config_dict)
        except Exception:
            LOGGER.exception("Failed to migrate private config.")

        result = PrivateConfig.from_dict(private_config_dict)
        return result

    def _update_private_config(self):
        with open(self._private_config_path, "w") as f:
            config_json = self._private_config.to_json()
            f.write(json.dumps(json.loads(config_json), indent=4, sort_keys=True))
        self.log_private_config(log_level=logging.DEBUG)

    def load_public_config(self) -> None:
        """For loading the public config from its file."""
        self.public_config = aqt.mw.addonManager.getConfig(ADDON_PATH.name)

    def save_public_config(self) -> None:
        """For saving the public config to its file."""
        aqt.mw.addonManager.writeConfig(ADDON_PATH.name, self.public_config)

    def save_token(self, token: str):
        token_changed = self.token() != token

        # aqt.mw.pm.set_ankihub_token(token)
        aqt.mw.pm.profile["thirdPartyAnkiHubToken"] = token

        if self._private_config is not None:
            self._private_config.auth_app_url = self.app_url if token else None
            self._update_private_config()

        if token_changed:
            for func in self.token_change_hook:
                # Prevent potential exceptions from being backpropagated to the caller.
                aqt.mw.taskman.run_on_main(func)

    def save_user_email(self, user_email: str):
        # aqt.mw.pm.set_ankihub_username(user_email)
        aqt.mw.pm.profile["thirdPartyAnkiHubUsername"] = user_email

    def save_username(self, username: str):
        if not self._private_config.user_details:
            self._private_config.user_details = {}
        self._private_config.user_details["username"] = username
        self._update_private_config()

    def update_last_deck_sync(self):
        last_deck_sync = datetime.now().isoformat()
        self._private_config.user_details["last_deck_sync"] = last_deck_sync
        self._update_private_config()

    def set_onboarding_tutorial_pending(self, pending: bool):
        self._private_config.onboarding_tutorial_pending = pending
        self._update_private_config()

    def set_onboarding_tutorial_show_on_sync(self, show_on_sync: bool):
        self._private_config.onboarding_tutorial_show_on_sync = show_on_sync
        self._update_private_config()

    def set_show_step_deck_tutorial(self, show: bool):
        self._private_config.show_step_deck_tutorial = show
        self._update_private_config()

    def set_step_deck_tutorial_pending(self, pending: bool):
        self._private_config.step_deck_tutorial_pending = pending
        self._update_private_config()

    def save_latest_deck_update(self, ankihub_did: uuid.UUID, latest_update: Optional[datetime]):
        self.deck_config(ankihub_did).latest_update = latest_update
        self._update_private_config()

    def save_latest_deck_media_update(self, ankihub_did: uuid.UUID, latest_media_update: Optional[datetime]):
        self.deck_config(ankihub_did).latest_media_update = latest_media_update
        self._update_private_config()

    def set_download_full_deck_on_next_sync(self, ankihub_did: uuid.UUID, download_full_deck: bool):
        self.deck_config(ankihub_did).download_full_deck_on_next_sync = download_full_deck
        self._update_private_config()

    def save_last_sent_summary_date(self, last_summary_sent_date: Optional[date]):
        self._private_config.last_sent_summary_date = last_summary_sent_date
        self._update_private_config()

    def set_subdecks(self, ankihub_did: uuid.UUID, subdecks: bool):
        self.deck_config(ankihub_did).subdecks_enabled = subdecks
        self._update_private_config()

    def set_suspend_new_cards_of_new_notes(self, ankihub_did: uuid.UUID, suspend: bool):
        self.deck_config(ankihub_did).suspend_new_cards_of_new_notes = suspend
        self._update_private_config()

    def set_suspend_new_cards_of_existing_notes(self, ankihub_did: uuid.UUID, suspend: SuspendNewCardsOfExistingNotes):
        self.deck_config(ankihub_did).suspend_new_cards_of_existing_notes = suspend
        self._update_private_config()

    def set_auto_protect_fields_when_edited(self, ankihub_did: uuid.UUID, value: bool) -> None:
        self.deck_config(ankihub_did).auto_protect_fields_when_edited = value
        self._update_private_config()

    def set_globally_protected_fields(self, ankihub_did: uuid.UUID, protected_fields: Dict[int, List[str]]) -> None:
        deck_config = self.deck_config(ankihub_did)
        if deck_config.globally_protected_fields == protected_fields:
            return
        deck_config.globally_protected_fields = protected_fields
        self._update_private_config()

    def globally_protected_fields(self, ankihub_did: uuid.UUID) -> Dict[int, List[str]]:
        # Return a copy so callers can't mutate the cached map.
        return {mid: list(names) for mid, names in self.deck_config(ankihub_did).globally_protected_fields.items()}

    def set_last_deselected_fields(self, ankihub_did: uuid.UUID, mid: int, fields: List[str]) -> None:
        """Remember which fields the user explicitly deselected in the Suggest dialog for this
        (deck, note type), so a subsequent open keeps those fields unchecked while newly-edited
        fields default to checked.
        """
        store = self.deck_config(ankihub_did).last_deselected_fields_per_note_type
        if store.get(mid) == fields:
            return
        store[mid] = list(fields)
        self._update_private_config()

    def last_deselected_fields(self, ankihub_did: uuid.UUID, mid: int) -> List[str]:
        # Return a copy so callers can't mutate the cached list.
        return list(self.deck_config(ankihub_did).last_deselected_fields_per_note_type.get(mid, []))

    def set_ankihub_deleted_notes_behavior(
        self, ankihub_did: uuid.UUID, note_delete_behavior: BehaviorOnRemoteNoteDeleted
    ):
        self.deck_config(ankihub_did).behavior_on_remote_note_deleted = note_delete_behavior
        self._update_private_config()

    def set_feature_flags(self, feature_flags: Optional[dict]):
        self._private_config.feature_flags = feature_flags
        self._update_private_config()

    def set_show_enable_fsrs_reminder(self, show_remind: bool):
        self._private_config.show_enable_fsrs_reminder = show_remind
        self._update_private_config()

    def get_feature_flags(self) -> dict:
        # Feature flags are read from hooks which can run before the private config is set up
        # for the profile, e.g. while the toolbar is drawn during Anki's startup. Treat flags
        # as unset in that case instead of raising.
        if self._private_config is None:
            return {}
        return self._private_config.feature_flags

    def set_user_details(self, user_details: Optional[dict]):
        self._private_config.user_details = user_details
        self._update_private_config()

    def get_user_details(self) -> Optional[dict]:
        return self._private_config.user_details

    def add_deck(
        self,
        name: str,
        ankihub_did: uuid.UUID,
        anki_did: DeckId,
        user_relation: UserDeckRelation,
        behavior_on_remote_note_deleted: BehaviorOnRemoteNoteDeleted,
        latest_udpate: Optional[datetime] = None,
        subdecks_enabled: bool = False,
        has_note_embeddings: bool = False,
    ) -> None:
        """Add deck to the list of installed decks."""
        self._private_config.decks[ankihub_did] = DeckConfig(
            name=name,
            anki_id=DeckId(anki_did),
            user_relation=user_relation,
            subdecks_enabled=subdecks_enabled,
            suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ankihub_did),
            behavior_on_remote_note_deleted=behavior_on_remote_note_deleted,
            has_note_embeddings=has_note_embeddings,
        )
        # remove duplicates
        self.save_latest_deck_update(ankihub_did, latest_udpate)
        self._update_private_config()

    def update_deck(self, deck: Deck):
        """Update the deck config with the values from the Deck object."""
        deck_config = self.deck_config(deck.ah_did)

        # Only these fields are needed for the deck config
        deck_config.name = deck.name
        deck_config.user_relation = deck.user_relation
        deck_config.has_note_embeddings = deck.has_note_embeddings

        self._update_private_config()

    def remove_deck_and_its_extensions(self, ankihub_did: uuid.UUID) -> None:
        """Remove a deck. Also remove the deck extensions of the deck."""
        for deck_extension_id in config.deck_extensions_ids_for_ah_did(ankihub_did):
            config.remove_deck_extension(deck_extension_id)
        LOGGER.info("Removed deck extensions for deck", ah_did=ankihub_did)

        if self._private_config.decks.get(ankihub_did):
            self._private_config.decks.pop(ankihub_did)
            self._update_private_config()

    def log_private_config(self, log_level=logging.INFO):
        config_copy = deepcopy(self._private_config)
        LOGGER.log(log_level, "Private config", private_config=config_copy.to_dict())

    def set_home_deck(self, ankihub_did: uuid.UUID, anki_did: DeckId):
        self.deck_config(ankihub_did).anki_id = anki_did
        self._update_private_config()

    def deck_ids(self) -> List[uuid.UUID]:
        """Return the ankihub deck ids of the currently locally
        installed decks."""
        return list(self._private_config.decks.keys())

    def get_deck_uuid_by_did(self, did: DeckId) -> Optional[uuid.UUID]:
        decks = self._private_config.decks
        return next(
            (key for key in decks.keys() if decks[key].anki_id == did),
            None,
        )

    def deck_config(self, ankihub_did: uuid.UUID) -> Optional[DeckConfig]:
        return self._private_config.decks.get(ankihub_did)

    def deck_config_by_anki_did(self, anki_did: DeckId) -> Optional[DeckConfig]:
        decks = self._private_config.decks
        return next(
            (deck for deck in decks.values() if deck.anki_id == anki_did),
            None,
        )

    def token(self) -> Optional[str]:
        # return aqt.mw.pm.ankihub_token()
        return aqt.mw.pm.profile.get("thirdPartyAnkiHubToken")

    def user(self) -> Optional[str]:
        # return aqt.mw.pm.ankihub_username()
        return aqt.mw.pm.profile.get("thirdPartyAnkiHubUsername")

    def username(self) -> Optional[str]:
        return self._private_config.user_details.get("username")

    def username_or_email(self) -> Optional[str]:
        return self.username() or self.user()

    def user_id(self) -> Optional[int]:
        return self._private_config.user_details.get("id")

    def plan(self) -> Optional[str]:
        membership = self._private_config.user_details.get("memberships", [])
        if not membership:
            return None

        return membership[-1].get("plan")

    def is_staff(self) -> bool:
        return bool(self._private_config.user_details.get("is_staff"))

    def is_admin(self) -> bool:
        return bool(self._private_config.user_details.get("is_admin"))

    def is_beta_tester(self) -> bool:
        return bool(self._private_config.user_details.get("beta_tester"))

    def last_deck_sync(self) -> Optional[str]:
        return self._private_config.user_details.get("last_deck_sync")

    def onboarding_tutorial_pending(self) -> bool:
        return self._private_config.onboarding_tutorial_pending

    def onboarding_tutorial_show_on_sync(self) -> bool:
        return self._private_config.onboarding_tutorial_show_on_sync

    def show_step_deck_tutorial(self) -> bool:
        return self._private_config.show_step_deck_tutorial

    def step_deck_tutorial_pending(self) -> bool:
        return self._private_config.step_deck_tutorial_pending

    def ui_config(self) -> UIConfig:
        return self._private_config.ui

    def set_ui_config(self, ui_config: UIConfig):
        self._private_config.ui = ui_config
        self._update_private_config()

    def deck_extension_ids(self) -> List[int]:
        return list(self._private_config.deck_extensions.keys())

    def get_last_sent_summary_date(self) -> Optional[date]:
        return self._private_config.last_sent_summary_date

    def create_or_update_deck_extension_config(self, extension: DeckExtension) -> None:
        latest_update = (
            extension_config.latest_update if (extension_config := self.deck_extension_config(extension.id)) else None
        )

        self._private_config.deck_extensions[extension.id] = DeckExtensionConfig(
            ah_did=extension.ah_did,
            name=extension.name,
            owner_id=extension.owner_id,
            tag_group_name=extension.tag_group_name,
            description=extension.description,
            latest_update=latest_update,
        )
        self._update_private_config()

    def save_latest_extension_update(self, extension_id: int, latest_update: datetime) -> None:
        self.deck_extension_config(extension_id).latest_update = latest_update
        self._update_private_config()

    def deck_extension_config(self, extension_id: int) -> Optional[DeckExtensionConfig]:
        return self._private_config.deck_extensions.get(extension_id)

    def deck_extensions_ids_for_ah_did(self, ah_did: uuid.UUID) -> List[int]:
        result = [
            extension_id
            for extension_id in self.deck_extension_ids()
            if self.deck_extension_config(extension_id).ah_did == ah_did
        ]
        return result

    def remove_deck_extension(self, extension_id: int) -> None:
        self._private_config.deck_extensions.pop(extension_id)
        self._update_private_config()
        LOGGER.info("Removed deck extension.", extension_id=extension_id)

    def get_block_exam_subdecks(self) -> List[BlockExamSubdeckConfig]:
        """Get all block exam subdeck configurations."""
        return self._private_config.block_exams_subdecks or []

    def get_block_exam_subdeck_config(self, deck_id: DeckId) -> Optional[BlockExamSubdeckConfig]:
        """Get block exam subdeck configuration for a specific subdeck."""
        subdeck_config = next(
            (config_item for config_item in self.get_block_exam_subdecks() if config_item.subdeck_id == deck_id),
            None,
        )
        return subdeck_config

    def upsert_block_exam_subdeck(
        self,
        subdeck_id: DeckId,
        *,
        due_date: Optional[str],
        origin_hint: BlockExamSubdeckOrigin,
    ) -> BlockExamSubdeckConfig:
        """Add or update a block exam subdeck configuration.

        Preserves existing config_origin if one exists, otherwise uses origin_hint.

        Args:
            subdeck_id: The Anki subdeck ID
            due_date: Due date in YYYY-MM-DD format, or None
            origin_hint: Origin to use if creating a new config

        Returns:
            The upserted configuration
        """
        current = self.get_block_exam_subdecks()
        existing = next((c for c in current if c.subdeck_id == subdeck_id), None)

        effective_origin = existing.config_origin if (existing and existing.config_origin) else origin_hint

        updated = BlockExamSubdeckConfig(
            subdeck_id=subdeck_id,
            due_date=due_date,
            config_origin=effective_origin,
        )

        self._private_config.block_exams_subdecks = [c for c in current if c.subdeck_id != subdeck_id] + [updated]
        self._update_private_config()

        return updated

    def get_block_exam_subdeck_due_date(self, subdeck_id: DeckId) -> Optional[str]:
        """Get due date for a specific block exam subdeck."""
        config_item = self.get_block_exam_subdeck_config(subdeck_id)
        return config_item.due_date if config_item else None

    def remove_block_exam_subdeck(self, subdeck_id: DeckId) -> None:
        """Remove a block exam subdeck configuration.

        Args:
            subdeck_id: The Anki subdeck ID
        """
        current_configs = self.get_block_exam_subdecks()
        updated_configs = [c for c in current_configs if c.subdeck_id != subdeck_id]
        self._private_config.block_exams_subdecks = updated_configs
        self._update_private_config()

    def is_logged_in(self) -> bool:
        return bool(self.token())

    def set_api_version_on_last_sync(self, api_version: float) -> None:
        self._private_config.api_version_on_last_sync = api_version
        self._update_private_config()

    def set_schema_to_do_full_upload_for_once(self, col_schema: Optional[int]) -> None:
        self._private_config.schema_to_do_full_upload_for_once = col_schema
        self._update_private_config()

    def schema_to_do_full_upload_for_once(self) -> Optional[int]:
        return self._private_config.schema_to_do_full_upload_for_once

    def get_ah_did_by_name(self, name: str) -> Optional[uuid.UUID]:
        decks = self._private_config.decks
        return next((key for key in decks.keys() if decks[key].name == name), None)

    def get_fsrs_parameters_from_backup(self, conf_id: int) -> Tuple[int, List[float]]:
        backup_entry = self._get_fsrs_parameteters_backup_dict().get(str(conf_id), {}).get("previous", {})
        return (backup_entry.get("version", None), backup_entry.get("parameters", []))

    def backup_fsrs_parameters(self, conf_id: int, version: int, parameters: List[float]) -> bool:
        """
        Rotate current->previous for the given preset and store the provided
        parameters as the new “current” snapshot.
        Returns True if the parameters were changed, False if they were not.
        """
        fsrs_parameters_backup_dict: Dict = self._get_fsrs_parameteters_backup_dict()
        backup_entry = fsrs_parameters_backup_dict.setdefault(str(conf_id), {})
        new_current = {
            "version": version,
            "parameters": parameters,
        }
        if new_current == backup_entry.get("current"):
            return False

        if "current" in backup_entry:
            backup_entry["previous"] = backup_entry["current"]

        backup_entry["current"] = new_current
        self._update_fsrs_parameters_backup_dict(fsrs_parameters_backup_dict)
        return True

    def _get_fsrs_parameteters_backup_dict(self) -> Dict[str, Any]:
        return aqt.mw.col.get_config(FSRS_PARAMETERS_BACKUP_KEY, {})

    def _update_fsrs_parameters_backup_dict(self, fsrs_parameters_backup_dict: Dict[str, Any]) -> None:
        aqt.mw.col.set_config(FSRS_PARAMETERS_BACKUP_KEY, fsrs_parameters_backup_dict)

    def get_days_since_last_enable_fsrs_reminder(self) -> Optional[int]:
        """Get the number of days since the last Enable FSRS reminder."""
        last_reminder_date_str = aqt.mw.col.get_config(ENABLE_FSRS_LAST_REMINDER_DATE_KEY)

        if not last_reminder_date_str:
            return None

        try:
            last_reminder_date = datetime.fromisoformat(last_reminder_date_str)
            days_since_last_reminder = (datetime.now() - last_reminder_date).days
            return days_since_last_reminder
        except (ValueError, TypeError):  # pragma: no cover
            return None

    def set_last_enable_fsrs_reminder_date(self, date_: Optional[date]) -> None:
        """Set the date of the last Enable FSRS reminder."""
        if date_ is None:
            aqt.mw.col.set_config(ENABLE_FSRS_LAST_REMINDER_DATE_KEY, None)
        else:
            aqt.mw.col.set_config(
                ENABLE_FSRS_LAST_REMINDER_DATE_KEY,
                date_.isoformat(),
            )

    def get_days_since_last_fsrs_optimize_reminder(self) -> Optional[int]:
        """Get the number of days since the last FSRS optimization reminder."""
        last_optimization_reminder_date_str = aqt.mw.col.get_config(FSRS_LAST_OPTIMIZATION_REMINDER_DATE_KEY)

        if not last_optimization_reminder_date_str:
            return None

        try:
            last_optimization_reminder_date = datetime.fromisoformat(last_optimization_reminder_date_str)
            days_since_last_reminder = (datetime.now() - last_optimization_reminder_date).days
            return days_since_last_reminder
        except (ValueError, TypeError):  # pragma: no cover
            return None

    def set_last_fsrs_optimization_reminder_date(self, date_: Optional[date]) -> None:
        """Set the date of the last FSRS optimization reminder."""
        if date_ is None:
            aqt.mw.col.set_config(FSRS_LAST_OPTIMIZATION_REMINDER_DATE_KEY, None)
        else:
            aqt.mw.col.set_config(
                FSRS_LAST_OPTIMIZATION_REMINDER_DATE_KEY,
                date_.isoformat(),
            )


def _get_build_config() -> dict:
    build_config_path = ADDON_PATH / "build_config.json"
    try:
        with open(build_config_path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


config = _Config()

_native_ankihub_token_hook_installed = False


def setup_native_ankihub_token_hook() -> None:
    """Fire token_change_hook when Anki Preferences sets the AnkiHub token.

    Preferences → Syncing → AnkiHub login/logout uses ProfileManager.set_ankihub_token,
    which writes the same profile key as Config.save_token but does not notify the add-on.
    Without this bridge, feature flags are not refreshed after that login path, so gated
    behavior (e.g. the AnkiWeb magic-code login dialog) stays inactive until another refresh.
    """
    global _native_ankihub_token_hook_installed
    if _native_ankihub_token_hook_installed:
        return

    from anki.hooks import wrap
    from aqt.profiles import ProfileManager

    if not hasattr(ProfileManager, "set_ankihub_token"):
        LOGGER.info("ProfileManager.set_ankihub_token not available; skipping native token hook.")
        return

    def _on_set_ankihub_token(*args: Any, **kwargs: Any) -> None:
        _old = kwargs.pop("_old")
        pm = args[0]
        val = args[1] if len(args) > 1 else kwargs.get("val")
        previous = pm.ankihub_token() if getattr(pm, "profile", None) else None
        _old(*args, **kwargs)
        if previous == val:
            return
        for func in config.token_change_hook:
            # Match Config.save_token: run on main so hook exceptions stay isolated.
            aqt.mw.taskman.run_on_main(func)

    ProfileManager.set_ankihub_token = wrap(  # type: ignore[method-assign]
        ProfileManager.set_ankihub_token,
        _on_set_ankihub_token,
        "around",
    )
    _native_ankihub_token_hook_installed = True
    LOGGER.info("Set up native AnkiHub token change hook.")


def setup_profile_data_folder() -> bool:
    """Sets up the profile data folder for the currently open Anki profile.
    Returns False if the migration from the add-on version with no support for multiple Anki profiles
    needs yet to be done."""
    _assign_id_to_profile_if_not_exists()

    if not _maybe_migrate_profile_data_from_old_location():
        return False

    _maybe_migrate_addon_data_from_old_location()

    profile_files_path().mkdir(parents=True, exist_ok=True)

    LOGGER.info("Set up profile data folder.", anki_profile_id=get_anki_profile_id())

    return True


def _assign_id_to_profile_if_not_exists() -> None:
    """Assigns an id to the currently open profile if it doesn't have one."""
    if aqt.mw.pm.profile.get("ankihub_id") is not None:
        return

    new_profile_id = uuid.uuid4()
    _set_anki_profile_id(str(new_profile_id))

    LOGGER.info("Assigned new id to Anki profile.", anki_profile_id=new_profile_id)


def get_anki_profile_id() -> str:
    """Returns the id of the currently open Anki profile."""
    return aqt.mw.pm.profile[PROFILE_ID_FIELD_NAME]


def _set_anki_profile_id(profile_id: str) -> None:
    """Sets the id of the currently open Anki profile."""
    aqt.mw.pm.profile[PROFILE_ID_FIELD_NAME] = profile_id
    aqt.mw.pm.save()


def addon_dir_path() -> Path:
    addon_dir_name = aqt.mw.addonManager.addonFromModule(__name__)
    result = Path(aqt.mw.addonManager.addonsFolder(addon_dir_name))
    return result


def user_files_path() -> Path:
    # The contents of the user_files folder are retained during updates.
    # See https://addon-docs.ankiweb.net/addon-config.html#user-files
    result = addon_dir_path() / "user_files"
    return result


def profile_files_path() -> Path:
    """Path to the add-on data for this Anki profile."""
    # we need an id instead of using the profile name because profiles can be renamed
    cur_profile_id = get_anki_profile_id()
    result = ankihub_base_path() / cur_profile_id
    return result


def ankihub_db_path() -> Path:
    result = profile_files_path() / ANKIHUB_DB_FILENAME
    return result


def private_config_path() -> Path:
    result = profile_files_path() / PRIVATE_CONFIG_FILENAME
    return result


def _profile_data_exists_at_old_location() -> bool:
    result = (user_files_path() / PRIVATE_CONFIG_FILENAME).exists()
    return result


def _maybe_migrate_profile_data_from_old_location() -> bool:
    """Migration of add-on files from before the add-on added support for multiple Anki profiles was added
    into a profile-specific folder.
    Returns True if the data was migrated and False if it remains at the old location.
    """
    if not _profile_data_exists_at_old_location():
        LOGGER.info("No data to migrate.")
        return True

    if len(aqt.mw.pm.profiles()) > 1:
        if not askUser(
            (
                "The AnkiHub add-on now has support for multiple Anki profiles!<br><br>"
                "Is this the profile that you were using AnkiHub with before?<br>"
            ),
            title="AnkiHub",
        ):
            showInfo(
                "Please switch to the profile that you were using AnkiHub with before (File -> Switch Profile)."
                "The add-on will then again ask you if this is the correct profile.<br><br>"
                "<b>Note that you won't be able to use the AnkiHub add-on until you do this.</b>"
            )
            return False

    # move database, config and log files to profile folder
    try:
        for file in user_files_path().glob("*"):
            if not _file_should_be_migrated(file):
                continue

            copyfile(file, profile_files_path() / file.name)
    except Exception as e:
        LOGGER.exception("Failed to migrate profile data from user_files to profile folder.")
        # remove the profile folder to avoid a partial migration
        rmtree(profile_files_path())
        raise e

    # delete old files after all files have been copied successfully
    for file in user_files_path().glob("*"):
        if not _file_should_be_migrated(file):
            continue

        file.unlink()

    return True


def _file_should_be_migrated(file_path: Path) -> bool:
    result = (
        file_path.is_file()
        and not str(file_path.name).startswith("README")
        and not re.match(r".+\.log(\.\d+)?$", file_path.name)
    )
    return result


def _maybe_migrate_addon_data_from_old_location() -> None:
    """Migrate profile data folders from user_files to ankihub_base_path() if they exist in user_files."""
    ankihub_base_path().mkdir(parents=True, exist_ok=True)

    for file in user_files_path().glob("*"):
        if not file.is_dir():
            continue

        try:
            uuid.UUID(file.name)
        except ValueError:
            continue
        else:
            # Only move the folder if it's name is a uuid, otherwise it's not an add-on data folder
            move(file, ankihub_base_path() / file.name)
            LOGGER.info("Migrated add-on data for profile.", profile_folder_name=file.name)


def ankihub_base_path() -> Path:
    """Path to the folder where the add-on stores its data."""
    if path_from_env_var := os.getenv("ANKIHUB_BASE_PATH"):
        return Path(path_from_env_var)

    anki_base = Path(aqt.mw.pm._default_base())
    result = anki_base.parent / "AnkiHub"
    return result


def log_file_path() -> Path:
    """Path to the add-on log file."""
    result = ankihub_base_path() / "ankihub.log"
    result.parent.mkdir(parents=True, exist_ok=True)
    return result


def _stdout_handler() -> logging.Handler:
    return logging.StreamHandler(stream=sys.stdout)


def _file_handler() -> logging.Handler:
    return RotatingFileHandler(log_file_path(), maxBytes=3000000, backupCount=5, encoding="utf-8")


def _structlog_formatter(renderer) -> logging.Formatter:
    formatter = structlog.stdlib.ProcessorFormatter(
        # These run ONLY on `logging` entries that do NOT originate within
        # structlog.
        foreign_pre_chain=SHARED_LOG_PROCESSORS,
        # These run on ALL entries after the pre_chain is done.
        processors=[
            # Remove _record & _from_structlog.
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
    )
    return formatter


def setup_logger():
    structlog.configure(
        processors=SHARED_LOG_PROCESSORS
        + [
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    STD_LOGGER.propagate = False
    STD_LOGGER.setLevel(logging.DEBUG)

    _setup_stdout_handler()
    _setup_file_handler()

    if ADDON_VERSION != "dev":
        _setup_datadog_handler()

    _fix_runtime_error_on_shutdown()


def _fix_runtime_error_on_shutdown() -> None:
    # Fix 'RuntimeError: wrapped C/C++ object of type ErrorHandler has been deleted' on shutdown
    # by making the sentry logger write to stdout instead of stderr.
    # sys.stderr is overwritten by aqt.ErrorHandler to itself, which is deleted on shutdown.
    # Without this, the logger would try to write to the deleted ErrorHandler object and raise an error.
    sentry_logger = logging.getLogger("sentry_sdk.errors")
    for handler in sentry_logger.handlers:
        if isinstance(handler, logging.StreamHandler):
            handler.setStream(sys.stdout)


def _setup_stdout_handler() -> None:
    stdout_handler_ = _stdout_handler()
    stdout_handler_.setLevel(logging.INFO)
    stdout_handler_.setFormatter(
        _structlog_formatter(
            # Colors were causing issues on Windows, so we disable them there.
            structlog.dev.ConsoleRenderer(colors=not is_win),
        )
    )
    STD_LOGGER.addHandler(stdout_handler_)


def _setup_file_handler() -> None:
    log_file_path().parent.mkdir(parents=True, exist_ok=True)
    file_handler_ = _file_handler()
    file_handler_.setLevel(logging.DEBUG if config.public_config.get("debug_level_logs", False) else logging.INFO)
    file_handler_.setFormatter(
        _structlog_formatter(
            structlog.dev.ConsoleRenderer(colors=False),
        )
    )
    STD_LOGGER.addHandler(file_handler_)


def _setup_datadog_handler():
    datadog_handler = DatadogLogHandler()
    datadog_handler.setLevel(logging.INFO)
    datadog_handler.setFormatter(_structlog_formatter(structlog.processors.JSONRenderer()))
    STD_LOGGER.addHandler(datadog_handler)


class DatadogLogHandler(logging.Handler):
    """
    A custom logging handler that sends logs to Datadog.

    This handler buffers log records and sends them to Datadog either when the buffer is full
    or when a certain amount of time has passed since the last send operation.
    """

    def __init__(self, capacity: int = 50, send_interval: int = 60 * 5):
        super().__init__()
        self.buffer: List[logging.LogRecord] = []
        self.capacity: int = capacity
        self.send_interval: int = send_interval
        self.last_send_time: float = time.time()
        self.createLock()
        self.flush_thread: threading.Thread = threading.Thread(target=self._periodic_flush)
        # Make the thread a daemon so that it doesn't prevent Anki from closing
        self.flush_thread.daemon = True
        self.flush_thread.start()

    def emit(self, record: logging.LogRecord) -> None:
        with self.lock:
            self.buffer.append(record)
            if len(self.buffer) >= self.capacity:
                self.flush(in_background=True)

    def flush(self, in_background=False) -> None:
        # flush is also called when the logging module shuts down when Anki is closing.
        # in_background=False is used to not create a new thread when the add-on is closing,
        # as this leads to an error in the shutdown, because at this point no new threads can be created.
        feature_flags = config.get_feature_flags()

        if not feature_flags.get("send_addon_logs_to_datadog", False):
            with self.lock:
                # Clear the buffer to prevent it from growing indefinitely.
                self.buffer = []
            return

        with self.lock:
            if not self.buffer:
                return
            records_to_send: List[logging.LogRecord] = self.buffer
            self.buffer = []
            self.last_send_time = time.time()
            if in_background:
                threading.Thread(target=self._send_logs_to_datadog, args=(records_to_send,)).start()
            else:
                self._send_logs_to_datadog(records_to_send)

    def _periodic_flush(self) -> None:
        while True:
            time.sleep(self.send_interval)
            with self.lock:
                if time.time() - self.last_send_time >= self.send_interval:
                    self.flush(in_background=True)

    def _send_logs_to_datadog(self, records: List[logging.LogRecord]) -> None:
        body = [
            {
                "ddsource": "anki_addon",
                "ddtags": (
                    f"addon_version:{ADDON_VERSION},anki_version:{ANKI_VERSION},"
                    f"platform:{platform.platform()},ankihub_server:{config.ankihub_server()}"
                ),
                "hostname": socket.gethostname(),
                "service": "ankihub_addon",
                "username": config.username_or_email(),
                **json.loads(self.format(record)),
            }
            for record in records
        ]

        headers = {
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
            "DD-API-KEY": "pub573b4cee7263687d0323a12cf5a30a52",
        }

        compressed_body = gzip.compress(json.dumps(body).encode())

        try:
            # Use a session with context manager to ensure proper connection cleanup
            with requests.Session() as session:
                response = session.post(
                    "https://http-intake.logs.datadoghq.com/api/v2/logs",
                    headers=headers,
                    data=compressed_body,
                )

                if response.status_code != 202:  # pragma: no cover
                    LOGGER.warning(
                        "Unexpected status code when sending logs to Datadog.",
                        status_code=response.status_code,
                        response_text=response.text,
                    )
        except (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
        ) as e:  # pragma: no cover
            LOGGER.warning("Connection error or timeout when sending logs to Datadog.", exc_info=e)
            return
        except requests.exceptions.RequestException:  # pragma: no cover
            LOGGER.exception("An unexpected error occurred when sending logs to Datadog")
            return


version_file = Path(__file__).parent / "VERSION"
with version_file.open() as f:
    ADDON_VERSION: str = f.read().strip()

try:
    manifest = json.loads((Path(__file__).parent / "manifest.json").read_text())
    ANKIWEB_ID = manifest.get("ankiweb_id")
except (FileNotFoundError, KeyError):
    ANKIWEB_ID = 1322529746


url_view_note = lambda: f"{config.app_url}/decks/notes/"  # noqa: E731
url_view_note_history = (
    lambda: f"{config.app_url}/decks/{{ankihub_did}}/suggestions/?search=note:{{ankihub_nid}},state:closed"
)  # noqa: E731
url_view_deck = lambda: f"{config.app_url}/decks/"  # noqa: E731
url_help = lambda: f"{config.app_url}/help"  # noqa: E731
url_decks = lambda: f"{config.app_url}/explore"  # noqa: E731
url_deck_base = lambda: f"{config.app_url}/decks"  # noqa: E731
url_flashcard_selector = lambda deck_id: f"{config.app_url}/ai/{deck_id}/flashcard-selector"  # noqa: E731
url_flashcard_selector_embed = lambda deck_id: f"{config.app_url}/ai/{deck_id}/flashcard-selector-embed?is_on_anki=true"  # noqa: E731
url_plans_page = lambda: f"{config.app_url}/memberships/plans/"  # noqa: E731
url_mh_integrations_preview = lambda resource_slug: f"{config.app_url}/integrations/mcgraw-hill/preview/{resource_slug}"  # noqa: E731
url_login = lambda: f"{config.app_url}/accounts/login"  # noqa: E731


# is_on_anki and launch_deck_id only apply to the page shown inside Anki. try_again makes the
# page retry the viewed Search on load if it failed, so the browser would retry it too.
_EMBED_QUERY_PARAMS_TO_DROP = {"is_on_anki", "launch_deck_id", "try_again"}

_EMBED_PATH_RE = re.compile(r"(?P<prefix>/ai/[^/]+/)(?P<page>flashcard-selector|smart-search)-embed(?P<rest>/.*)?")


def url_non_embed_for(embed_url: str) -> Optional[str]:
    """Return the web browser URL for an embedded Smart Search page, or None if it isn't one."""
    url = urlsplit(embed_url)
    app_url = urlsplit(config.app_url)
    if (url.scheme, url.netloc) != (app_url.scheme, app_url.netloc):
        return None

    match = _EMBED_PATH_RE.fullmatch(url.path)
    if not match:
        return None

    path = f"{match['prefix']}{match['page']}{match['rest'] or ''}"
    query = "&".join(
        param for param in url.query.split("&") if param and param.split("=", 1)[0] not in _EMBED_QUERY_PARAMS_TO_DROP
    )
    return urlunsplit((url.scheme, url.netloc, path, query, ""))


ANKIHUB_NOTE_TYPE_FIELD_NAME = "ankihub_id"
ADDON_PACKAGE = __name__.split(".")[0]
ICONS_PATH = ADDON_PATH / "gui/icons"

TOKEN_SLUG = "token"
USER_EMAIL_SLUG = "user_email"

USER_SUPPORT_EMAIL_SLUG = "support@ankihub.net"


ANKI_VERSION = buildinfo.version
ANKI_INT_VERSION = point_version()
FSRS_VERSION = get_fsrs_version()

# Minimum Anki version for which the AnkiHub add-on provides FSRS features
MIN_ANKI_VERSION_FOR_FSRS_FEATURES = 241100

USER_FILES_PATH = Path(__file__).parent / "user_files"


class AnkiHubCommands(Enum):
    CHANGE = "Suggest a change"
    NEW = "Suggest a new note"


RATIONALE_FOR_CHANGE_MAX_LENGTH = 1024

# Daily review summaries are sent for days which were at least this many days ago.
# We are sending the summaries for days in the past to give users time to sync their reviews
# from other devices.
DELAY_FOR_SENDING_DAILY_REVIEW_SUMMARIES = 3


def get_end_cutoff_date_for_sending_review_summaries() -> date:
    return date.today() - timedelta(days=DELAY_FOR_SENDING_DAILY_REVIEW_SUMMARIES)


ANKI_VERSION_23_10_00 = 231000

ANKING_NOTE_TYPES_ADDON_ANKIWEB_ID = 952691989
ANKING_NOTE_TYPES_ADDON_MODULE_NAME = "anking_note_types"

PROJEKTANKI_NOTE_TYPES_ADDON_ANKIWEB_ID = 2058530482
PROJEKTANKI_NOTE_TYPES_ADDON_MODULE_NAME = "projekt_anki_notetypes"


def is_anking_note_types_addon_installed():
    addon_dir_names = set(x.dir_name for x in aqt.mw.addonManager.all_addon_meta())
    return (
        str(ANKING_NOTE_TYPES_ADDON_ANKIWEB_ID) in addon_dir_names
        or ANKING_NOTE_TYPES_ADDON_MODULE_NAME in addon_dir_names
    )


def is_projektanki_note_types_addon_installed():
    addon_dir_names = set(x.dir_name for x in aqt.mw.addonManager.all_addon_meta())
    return (
        str(PROJEKTANKI_NOTE_TYPES_ADDON_ANKIWEB_ID) in addon_dir_names
        or PROJEKTANKI_NOTE_TYPES_ADDON_MODULE_NAME in addon_dir_names
    )
