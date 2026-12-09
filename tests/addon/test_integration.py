import copy
import importlib
import json
import os
import re
import shutil
import tempfile
import uuid
from concurrent.futures import Future
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import sleep, time
from typing import Any, Callable, Dict, Iterator, List, Optional, Protocol, Set, Tuple, Union, cast
from unittest.mock import Mock
from zipfile import ZipFile

import aqt
import pytest
import requests_mock
from anki.cards import Card, CardId
from anki.consts import (
    QUEUE_TYPE_NEW,
    QUEUE_TYPE_SUSPENDED,
    REVLOG_CRAM,
    REVLOG_LRN,
    REVLOG_RELRN,
    REVLOG_RESCHED,
    REVLOG_REV,
)
from anki.decks import DeckConfigId, DeckId, FilteredDeckConfig
from anki.errors import NotFoundError
from anki.models import NotetypeDict, NotetypeId
from anki.notes import Note, NoteId
from anki.sync import SyncAuth, SyncStatus
from aqt import AnkiQt, QMenu, dialogs
from aqt.addcards import AddCards
from aqt.addons import InstallOk
from aqt.browser import Browser, SearchContext
from aqt.browser.sidebar.item import SidebarItem
from aqt.browser.sidebar.tree import SidebarTreeView
from aqt.deckoptions import DeckOptionsDialog
from aqt.gui_hooks import (
    browser_did_search,
    browser_will_show,
    browser_will_show_context_menu,
    deck_options_did_load,
    overview_will_render_bottom,
)
from aqt.importing import AnkiPackageImporter
from aqt.qt import QAction, QDialog, QEvent, QLabel, Qt, QToolButton, QUrl, QWebEnginePage, QWidget, sip
from aqt.theme import theme_manager
from aqt.webview import AnkiWebView
from pytest import fixture
from pytest_anki import AnkiSession
from pytest_mock import MockerFixture
from pytestqt.qtbot import QtBot  # type: ignore
from requests import Response  # type: ignore
from requests_mock import Mocker

from ankihub.addon_ankihub_client import CollectionNotAvailableError
from ankihub.gui.block_exam_dialog import BlockExamSubdeckDialog
from ankihub.gui.enable_fsrs_dialog import ENABLE_FSRS_REMINDER_INTERVAL_DAYS, maybe_show_enable_fsrs_reminder
from ankihub.gui.optimize_fsrs_dialog import (
    FSRS_OPTIMIZATION_REMINDER_INTERVAL_DAYS,
    _optimize_fsrs_parameters,
    _show_fsrs_optimization_reminder,
    maybe_show_fsrs_optimization_reminder,
)
from ankihub.main.block_exam_subdecks import (
    add_notes_to_block_exam_subdeck,
    create_block_exam_subdeck,
    get_expired_block_exam_subdecks,
    move_subdeck_to_main_deck,
    set_subdeck_due_date,
)

from ..factories import DeckExtensionFactory, DeckFactory, DeckMediaFactory, NoteInfoFactory
from ..fixtures import (
    AddAnkiNote,
    ImportAHNote,
    ImportAHNoteType,
    InstallAHDeck,
    LatestInstanceTracker,
    MockDownloadAndInstallDeckDependencies,
    MockShowDialogWithCB,
    MockStudyDeckDialogWithCB,
    MockSuggestionDialog,
    SetFeatureFlagState,
    add_basic_anki_note_to_deck,
    add_field_to_local_note_type,
    bulk_filters_from_diffs,
    create_anki_deck,
    create_or_get_ah_version_of_note_type,
    make_review_histories,
    note_type_with_field_names,
    record_review,
    record_review_for_anki_nid,
    record_review_histories,
)
from .conftest import TEST_PROFILE_ID

# workaround for vscode test discovery not using pytest.ini which sets this env var
# has to be set before importing ankihub
os.environ["SKIP_INIT"] = "1"

from ankihub import entry_point, settings
from ankihub.addon_ankihub_client import AddonAnkiHubClient as AnkiHubClient
from ankihub.ankihub_client import (
    API_VERSION,
    AnkiHubHTTPError,
    ChangeNoteSuggestion,
    Deck,
    Field,
    NewNoteSuggestion,
    NoteCustomization,
    NoteInfo,
    OptionalTagSuggestion,
    SuggestionType,
    TagGroupValidationResponse,
    UserDeckRelation,
)
from ankihub.ankihub_client.ankihub_client import (
    ANKIHUB_DATETIME_FORMAT_STR,
    DEFAULT_API_URL,
    DeckExtensionUpdateChunk,
    _to_ankihub_note_type,
    _transform_notes_data,
)
from ankihub.ankihub_client.models import (
    DeckMediaUpdateChunk,
    DeckUpdates,
    NotesAction,
    NotesActionChoices,
    UserDeckExtensionRelation,
)
from ankihub.common_utils import get_media_names_from_note_field
from ankihub.db import ankihub_db
from ankihub.db.models import AnkiHubNote
from ankihub.gui import decks_dialog, editor, utils
from ankihub.gui.auto_sync import (
    SYNC_RATE_LIMIT_SECONDS,
    _maybe_sync_with_ankihub,
    _setup_ankihub_sync_on_ankiweb_sync,
)
from ankihub.gui.browser import custom_columns
from ankihub.gui.browser import setup as setup_browser
from ankihub.gui.browser.browser import (
    ChatbotDialog,
    ModifiedAfterSyncSearchNode,
    NewNoteSearchNode,
    SuggestionTypeSearchNode,
    UpdatedInTheLastXDaysSearchNode,
    _on_protect_fields_action,
    _on_reset_deck_action,
    _on_reset_local_changes_action,
    _on_reset_optional_tags_action,
)
from ankihub.gui.browser.custom_search_nodes import (
    AnkiHubNoteSearchNode,
    AnkiHubNoteTypeSearchNode,
    UpdatedSinceLastReviewSearchNode,
)
from ankihub.gui.browser.rich_tooltip import RichTooltip
from ankihub.gui.browser.sidebar_tooltip import RICH_TOOLTIP_ATTR
from ankihub.gui.changes_require_full_sync_dialog import ChangesRequireFullSyncDialog
from ankihub.gui.config_dialog import get_config_dialog_manager, setup_config_dialog_manager
from ankihub.gui.deck_options import _backup_fsrs_parameters, _can_revert_from_fsrs_parameters
from ankihub.gui.deck_updater import _AnkiHubDeckUpdater, ah_deck_updater
from ankihub.gui.decks_dialog import DeckManagementDialog
from ankihub.gui.editor import (
    NOTE_DELETED_TOOLTIP,
    SUGGESTION_BTN_ID,
    _default_suggestion_button_tooltip,
    _on_field_unfocus_auto_protect,
    _on_suggestion_button_press,
)
from ankihub.gui.errors import upload_logs_and_data_in_background
from ankihub.gui.exceptions import (
    AnkiWebSyncStatusError,
    DeckDownloadAndInstallError,
    FullSyncCancelled,
    RemoteDeckNotFoundError,
)
from ankihub.gui.flashcard_selector_dialog import FlashCardSelectorDialog
from ankihub.gui.js_message_handling import (
    ADD_TO_BLOCK_EXAM_SUBDECK,
    GET_NOTE_SUSPENSION_STATES_PYCMD,
    OPEN_BROWSER_PYCMD,
    SUSPEND_NOTES_PYCMD,
    TERMS_AGREEMENT_ACCEPTED,
    TERMS_AGREEMENT_NOT_ACCEPTED,
    UNSUSPEND_NOTES_PYCMD,
    _post_message_to_ankihub_js,
)
from ankihub.gui.media_sync import media_sync
from ankihub.gui.menu import (
    AnkiHubLogin,
    _maybe_show_onboarding_tutorial_after_login,
    menu_state,
    refresh_ankihub_menu,
)
from ankihub.gui.operations import ankihub_sync
from ankihub.gui.operations.db_check import ah_db_check
from ankihub.gui.operations.db_check.ah_db_check import check_ankihub_db
from ankihub.gui.operations.db_check.anki_db_check import _reset_decks
from ankihub.gui.operations.deck_installation import download_and_install_decks
from ankihub.gui.operations.new_deck_subscriptions import check_and_install_new_deck_subscriptions
from ankihub.gui.operations.utils import future_with_result
from ankihub.gui.optional_tag_suggestion_dialog import OptionalTagsSuggestionDialog
from ankihub.gui.overview import FLASHCARD_SELECTOR_OPEN_BUTTON_ID, FLASHCARD_SELECTOR_SYNC_NOTES_ACTIONS_PYCMD
from ankihub.gui.suggestion_dialog import (
    EMPTY_STATE_SUBTITLE,
    EMPTY_STATE_TITLE,
    IncludeInSuggestionWidget,
    SuggestionDialog,
    open_suggestion_dialog_for_bulk_suggestion,
    open_suggestion_dialog_for_single_suggestion,
)
from ankihub.gui.utils import _Dialog, bring_to_front, robust_filter
from ankihub.gui.webview import (
    WEBVIEW_DIALOG_ESCAPE_PYCMD,
    AnkiHubWebView,
    AnkiHubWebViewDialog,
    SheetFilePickerWebPage,
)
from ankihub.main.deck_creation import create_ankihub_deck, modified_note_type
from ankihub.main.deck_options import ANKIHUB_PRESET_NAME, get_fsrs_parameters
from ankihub.main.deck_unsubscribtion import uninstall_deck
from ankihub.main.exceptions import ChangesRequireFullSyncError
from ankihub.main.exporting import to_note_data
from ankihub.main.importing import AnkiHubImporter, AnkiHubImportResult, change_note_types_of_notes
from ankihub.main.note_conversion import (
    ADDON_INTERNAL_TAGS,
    ANKI_INTERNAL_TAGS,
    TAG_FOR_OPTIONAL_TAGS,
    TAG_FOR_PROTECTING_ALL_FIELDS,
    TAG_FOR_PROTECTING_FIELDS,
)
from ankihub.main.note_deletion import TAG_FOR_DELETED_NOTES
from ankihub.main.note_type_management import add_note_type, add_note_type_fields, update_note_type_templates_and_styles
from ankihub.main.reset_local_changes import reset_local_changes_to_notes
from ankihub.main.subdecks import SUBDECK_TAG, build_subdecks_and_move_cards_to_them, flatten_deck
from ankihub.main.suggestions import (
    ANKIHUB_DUPLICATE_ANKI_ID_ERROR,
    ANKIHUB_EMPTY_FIRST_FIELD_ERROR,
    ANKIHUB_NO_CHANGE_ERROR,
    ANKIHUB_NOTE_DOES_NOT_EXIST_ERROR,
    BulkNoteSuggestionsResult,
    BulkSuggestionFilters,
    ChangeSuggestionResult,
    PerNoteFilters,
    any_suggestible_from_diffs,
    compute_note_diffs,
    has_empty_first_field,
    resubmit_new_note_as_change_suggestion,
    suggest_new_note,
    suggest_note_update,
    suggest_notes_in_bulk,
)
from ankihub.main.utils import (
    ANKIHUB_CSS_COMMENT_RE,
    ANKIHUB_HTML_END_COMMENT,
    ANKIHUB_HTML_END_COMMENT_RE,
    ANKIHUB_SNIPPET_MARKER,
    ANKIHUB_SNIPPET_RE,
    all_dids,
    get_note_types_in_deck,
    md5_file_hash,
    note_ids_in_deck_hierarchy,
    note_type_contains_field,
)
from ankihub.settings import (
    ANKI_INT_VERSION,
    ANKIHUB_NOTE_TYPE_FIELD_NAME,
    FSRS_VERSION,
    MIN_ANKI_VERSION_FOR_FSRS_FEATURES,
    AnkiHubCommands,
    BehaviorOnRemoteNoteDeleted,
    BlockExamSubdeckOrigin,
    DeckConfig,
    DeckExtension,
    DeckExtensionConfig,
    SuspendNewCardsOfExistingNotes,
    ankihub_base_path,
    config,
    profile_files_path,
    url_flashcard_selector,
)
from ankihub.user_state import check_user_feature_access

SAMPLE_MODEL_ID = NotetypeId(1656968697414)
TEST_DATA_PATH = Path(__file__).parent.parent / "test_data"
SAMPLE_DECK_APKG = TEST_DATA_PATH / "small.apkg"
ANKIHUB_SAMPLE_DECK_APKG = TEST_DATA_PATH / "small_ankihub.apkg"
SAMPLE_NOTES_DATA = eval((TEST_DATA_PATH / "small_ankihub.txt").read_text())
SAMPLE_NOTE_TYPES: Dict[NotetypeId, NotetypeDict] = json.loads(
    (TEST_DATA_PATH / "small_ankihub_note_types.json").read_text()
)

# the package name in the manifest is "ankihub"
# the package name is used during the add-on installation process
# to determine the path to the add-on files which also determines if an existing add-on is updated
# or if a new add-on is installed
ANKIHUB_ANKIADDON_FILE = TEST_DATA_PATH / "ankihub.ankiaddon"


skip_test_fsrs_unsupported = pytest.mark.skipif(
    ANKI_INT_VERSION < MIN_ANKI_VERSION_FOR_FSRS_FEATURES,
    reason=(f"FSRS requires Anki ≥{MIN_ANKI_VERSION_FOR_FSRS_FEATURES}; you have {ANKI_INT_VERSION}"),
)


def wait_for_js_truthy(qtbot: QtBot, web: AnkiWebView, js_expr: str) -> None:
    """Poll the webview until `js_expr` evaluates truthy. Replaces fixed-wait + one-shot
    DOM checks, which are unreliable when content is injected asynchronously (CI load)."""

    def predicate() -> bool:
        with qtbot.wait_callback() as callback:
            web.evalWithCallback(js_expr, callback)
        return bool(callback.args[0])

    qtbot.wait_until(predicate)


class InstallSampleAHDeck(Protocol):
    def __call__(self) -> Tuple[DeckId, uuid.UUID]: ...


@fixture
def install_sample_ah_deck(
    anki_session_with_addon_data: AnkiSession,
    next_deterministic_uuid: Callable[[], uuid.UUID],
) -> InstallSampleAHDeck:
    ah_did = next_deterministic_uuid()

    def _install_sample_ah_deck():
        # Can only be used in an anki_session_with_addon.profile_loaded() context
        anki_did = import_sample_ankihub_deck(ankihub_did=ah_did)
        config.add_deck(
            name="Testdeck",
            ankihub_did=ah_did,
            anki_did=anki_did,
            user_relation=UserDeckRelation.SUBSCRIBER,
            behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
        )
        return anki_did, ah_did

    return _install_sample_ah_deck


def import_sample_ankihub_deck(ankihub_did: uuid.UUID, assert_created_deck=True) -> DeckId:
    # import the deck from the notes data
    dids_before_import = all_dids()
    importer = AnkiHubImporter()
    local_did = importer.import_ankihub_deck(
        ankihub_did=ankihub_did,
        notes=ankihub_sample_deck_notes_data(),
        deck_name="Testdeck",
        is_first_import_of_deck=True,
        behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
        protected_fields={},
        protected_tags=[],
        note_types=SAMPLE_NOTE_TYPES,
        suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ankihub_did),
        suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
    ).anki_did
    new_dids = all_dids() - dids_before_import

    if assert_created_deck:
        assert len(new_dids) == 1
        assert local_did == list(new_dids)[0]

    return local_did


class CreateAnkiAHNote(Protocol):
    def __call__(
        self,
        ankihub_nid: uuid.UUID = None,
        note_type_id: Optional[NotetypeId] = None,
    ) -> Note: ...


@fixture
def create_anki_ah_note(
    anki_session_with_addon_data: AnkiSession,
    next_deterministic_uuid: Callable[[], uuid.UUID],
    next_deterministic_id: Callable[[], int],
) -> CreateAnkiAHNote:
    """This fixture returns a new Anki Note that has a AnkiHub note type by default and
    the fields of the note are pre-filled with deterministic values.
    If the note type has an ankihub_id field, it will be set to the given ankihub_nid.
    The note is not saved in any database.
    Can only be used in an anki_session_with_addon.profile_loaded() context.
    """

    def _make_ah_note(
        ankihub_nid: uuid.UUID = None,
        note_type_id: Optional[NotetypeId] = None,
    ) -> Note:
        mw = anki_session_with_addon_data.mw

        if ankihub_nid is None:
            ankihub_nid = next_deterministic_uuid()

        if note_type_id is None:
            note_type = create_or_get_ah_version_of_note_type(mw=mw, note_type=mw.col.models.by_name("Basic"))
        else:
            note_type = mw.col.models.get(note_type_id)
            assert note_type is not None

        note = mw.col.new_note(note_type)
        note.id = NoteId(next_deterministic_id())

        # fields of the note will be set to "old <field_name>"
        # except for the ankihub note_type field (if it exists) which will be set to the ankihub nid
        for field_cfg in note_type["flds"]:
            field_name: str = field_cfg["name"]
            note[field_name] = f"old {field_name.lower()}"

        if ANKIHUB_NOTE_TYPE_FIELD_NAME in note:
            note[ANKIHUB_NOTE_TYPE_FIELD_NAME] = str(ankihub_nid)

        note[ANKIHUB_NOTE_TYPE_FIELD_NAME] = str(ankihub_nid)
        note.tags = []
        note.guid = "old guid"
        return note

    return _make_ah_note


def ankihub_sample_deck_notes_data() -> List[NoteInfo]:
    notes_data_raw = _transform_notes_data(SAMPLE_NOTES_DATA)
    result = [NoteInfo.from_dict(x) for x in notes_data_raw]
    return result


@fixture
def mock_ankihub_sync_dependencies(
    mock_client_methods_called_during_ankihub_sync: None,
) -> None:
    # Set a fake token so that the deck update is not aborted
    config.save_token("test_token")


@pytest.fixture
def mock_client_methods_called_during_ankihub_sync(mocker: MockerFixture) -> None:
    mocker.patch.object(AnkiHubClient, "get_deck_subscriptions")
    mocker.patch.object(AnkiHubClient, "get_deck_extensions_by_deck_id")
    mocker.patch.object(AnkiHubClient, "is_media_upload_finished")
    mocker.patch.object(AnkiHubClient, "get_deck_media_updates")
    mocker.patch.object(AnkiHubClient, "send_card_review_data")
    mocker.patch.object(AnkiHubClient, "get_deck_by_id")
    mocker.patch.object(AnkiHubClient, "get_note_types_dict_for_deck", return_value={})
    # Called on the first sync of a profile to subscribe the user to the intro deck.
    mocker.patch.object(AnkiHubClient, "subscribe_to_deck")

    deck_updates_mock = Mock()
    deck_updates_mock.notes = []
    deck_updates_mock.latest_update = None
    deck_updates_mock.protected_fields = {}
    mocker.patch.object(AnkiHubClient, "get_deck_updates", return_value=deck_updates_mock)


class MockClientGetNoteType(Protocol):
    def __call__(self, note_types: List[NotetypeDict]) -> None: ...


@fixture
def mock_client_get_note_type(mocker: MockerFixture) -> MockClientGetNoteType:
    """Mock the get_note_type method of the AnkiHubClient to return the matching note type
    based on the id of the note type."""

    def _mock_client_note_types(note_types: List[NotetypeDict]) -> None:
        def note_type_by_id(self, note_type_id: int) -> NotetypeDict:
            result = next(
                (note_type for note_type in note_types if note_type["id"] == note_type_id),
                None,
            )
            assert result is not None
            return result

        mocker.patch.object(AnkiHubClient, "get_note_type", side_effect=note_type_by_id)

    return _mock_client_note_types


class SyncWithAnkiHub(Protocol):
    def __call__(self) -> None: ...


@pytest.fixture
def sync_with_ankihub(qtbot: QtBot) -> SyncWithAnkiHub:
    """Sync with AnkiHub and wait until the sync is done."""

    def _sync_with_ankihub() -> None:
        with qtbot.wait_callback() as callback:
            ankihub_sync.sync_with_ankihub(on_done=callback)

        future: Future = callback.kwargs.get("future") or callback.args[0]
        future.result()  # raises exception if there is one

    return _sync_with_ankihub


class CreateChangeSuggestion(Protocol):
    def __call__(self, note: Note, wait_for_media_upload: bool) -> Mock: ...


@pytest.fixture
def create_change_suggestion(qtbot: QtBot, mocker: MockerFixture, mock_client_media_upload: Mock):
    """Create a change suggestion for a note and wait for the background thread that uploads media to finish.
    Returns the mock for the create_change_note_suggestion method. It can be used to get information
    about the suggestion that was passed to the client."""

    entry_point.run()

    create_change_suggestion_mock = mocker.patch.object(
        AnkiHubClient,
        "create_change_note_suggestion",
    )

    def create_change_suggestion_inner(note: Note, wait_for_media_upload: bool):
        suggest_note_update(
            note=note,
            change_type=SuggestionType.NEW_CONTENT,
            comment="test",
            media_upload_cb=media_sync.start_media_upload,
        )

        if wait_for_media_upload:
            # Wait for the background thread that uploads the media to finish.
            qtbot.wait_until(lambda: mock_client_media_upload.call_count == 1)

        return create_change_suggestion_mock

    return create_change_suggestion_inner


class CreateNewNoteSuggestion(Protocol):
    def __call__(self, note: Note, ah_did: uuid.UUID, wait_for_media_upload: bool) -> Mock: ...


@pytest.fixture
def create_new_note_suggestion(qtbot: QtBot, mocker: MockerFixture, mock_client_media_upload: Mock):
    """Create a new note suggestion for a note and wait for the background thread that uploads media to finish.
    Returns the mock for the create_new_note_suggestion_mock method. It can be used to get information
    about the suggestion that was passed to the client."""

    entry_point.run()

    create_new_note_suggestion_mock = mocker.patch.object(
        AnkiHubClient,
        "create_new_note_suggestion",
    )

    def create_new_note_suggestion_inner(note: Note, ah_did: uuid.UUID, wait_for_media_upload: bool):
        suggest_new_note(
            note=note,
            comment="test",
            ankihub_did=ah_did,
            media_upload_cb=media_sync.start_media_upload,
        )

        if wait_for_media_upload:
            # Wait for the background thread that uploads the media to finish.
            qtbot.wait_until(lambda: mock_client_media_upload.call_count == 1)

        return create_new_note_suggestion_mock

    return create_new_note_suggestion_inner


class TestEntryPoint:
    def test_entry_point(self, anki_session_with_addon_data: AnkiSession, qtbot: QtBot):
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            qtbot.wait(1000)

        # this test is just to make sure the entry point doesn't crash
        # and that the add-on doesn't crash on Anki startup

    def test_on_profile_did_open_called_on_maybe_auto_sync(self, mocker: MockerFixture):
        # When CALL_ON_PROFILE_DID_OPEN_ON_MAYBE_AUTO_SYNC is True, _on_profile_did_open should be called
        # when maybe_auto_sync_on_open_close is called.
        # (It should not be called when the profile is getting closed. We are not checking this in this test.)
        mocker.patch("ankihub.entry_point.CALL_ON_PROFILE_DID_OPEN_ON_MAYBE_AUTO_SYNC", True)

        on_profile_did_open_mock = mocker.patch("ankihub.entry_point._on_profile_did_open")
        entry_point.run()
        aqt.mw.maybe_auto_sync_on_open_close(Mock())

        on_profile_did_open_mock.assert_called_once()

    def test_on_profile_will_close_skips_active_tutorial(self, mocker: MockerFixture):
        active_tutorial_mock = Mock()
        mocker.patch.object(entry_point.tutorial, "active_tutorial", active_tutorial_mock)
        close_for_profile_mock = mocker.patch.object(entry_point.media_sync, "close_for_profile")

        entry_point._on_profile_will_close()

        active_tutorial_mock.skip_tutorial.assert_called_once()
        close_for_profile_mock.assert_called_once()


# The JS in the webviews is flaky if not run in sequential mode
@pytest.mark.sequential
class TestEditor:
    @pytest.mark.parametrize(
        "note_fields_changed, suggest_deletion, logged_in",
        [
            (True, False, True),
            (False, False, True),
            (False, True, True),
            (True, False, False),
        ],
    )
    def test_create_change_note_suggestion(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        mock_suggestion_dialog: MockSuggestionDialog,
        qtbot: QtBot,
        note_fields_changed: bool,
        logged_in: bool,
        suggest_deletion: bool,
    ):
        editor.setup()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "is_logged_in", return_value=logged_in)

            mock_suggestion_dialog(
                user_cancels=False,
                suggestion_type=(SuggestionType.DELETE if suggest_deletion else SuggestionType.UPDATED_CONTENT),
            )

            create_change_note_suggestion_mock = mocker.patch.object(AnkiHubClient, "create_change_note_suggestion")

            show_tooltip_mock = mocker.patch("ankihub.gui.suggestion_dialog.show_tooltip")

            ah_did = install_ah_deck()
            ah_note = import_ah_note(ah_did=ah_did)
            anki_note = aqt.mw.col.get_note(NoteId(ah_note.anki_nid))

            if note_fields_changed:
                new_field_value = "new field value"
                anki_note["Front"] = new_field_value

            add_cards_dialog: AddCards = dialogs.open("AddCards", aqt.mw)
            add_cards_dialog.editor.set_note(anki_note)

            self.wait_suggestion_button_ready(qtbot=qtbot, mocker=mocker)

            self.assert_suggestion_button_text(
                qtbot=qtbot,
                addcards=add_cards_dialog,
                expected_text=AnkiHubCommands.CHANGE.value,
            )

            self.click_suggestion_button(add_cards_dialog)

            if not logged_in:
                # Assert that the login dialog was shown
                window: AnkiHubLogin = AnkiHubLogin._window
                qtbot.wait_until(lambda: window and window.isVisible())  # type: ignore
            elif note_fields_changed or suggest_deletion:
                # Assert that the suggestion was sent to the server with the correct data
                qtbot.wait_until(lambda: create_change_note_suggestion_mock.called)
                change_note_suggestion: ChangeNoteSuggestion = create_change_note_suggestion_mock.call_args.kwargs[
                    "change_note_suggestion"
                ]
                if suggest_deletion:
                    assert not change_note_suggestion.fields
                else:
                    assert change_note_suggestion.fields[0].value == new_field_value
            else:
                # Assert that no suggestion was sent to the server and that a tooltip was shown
                qtbot.wait_until(lambda: show_tooltip_mock.called)
                assert not create_change_note_suggestion_mock.called

            # Clear editor to prevent dialog that asks for confirmation to discard changes when closing the editor
            add_cards_dialog.editor.cleanup()

    @pytest.mark.parametrize("logged_in", [True, False])
    def test_create_new_note_suggestion(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        mock_suggestion_dialog: MockSuggestionDialog,
        install_ah_deck: InstallAHDeck,
        import_ah_note_type: ImportAHNoteType,
        qtbot: QtBot,
        logged_in: bool,
    ):
        editor.setup()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "is_logged_in", return_value=logged_in)
            mock_suggestion_dialog(user_cancels=False)

            create_new_note_suggestion_mock = mocker.patch.object(AnkiHubClient, "create_new_note_suggestion")

            ah_did = install_ah_deck()
            ah_note_type = import_ah_note_type(ah_did=ah_did)

            anki_note = aqt.mw.col.new_note(ah_note_type)
            field_value = "field value"
            anki_note["Front"] = field_value

            add_cards_dialog: AddCards = dialogs.open("AddCards", aqt.mw)
            add_cards_dialog.editor.set_note(anki_note)

            self.wait_suggestion_button_ready(qtbot=qtbot, mocker=mocker)

            self.assert_suggestion_button_text(
                qtbot=qtbot,
                addcards=add_cards_dialog,
                expected_text=AnkiHubCommands.NEW.value,
            )

            self.click_suggestion_button(add_cards_dialog)

            if not logged_in:
                # Assert that the login dialog was shown
                window: AnkiHubLogin = AnkiHubLogin._window
                qtbot.wait_until(lambda: window and window.isVisible())  # type: ignore
            else:
                # Assert that the suggestion was created with the correct data
                qtbot.wait_until(lambda: create_new_note_suggestion_mock.called)
                new_note_suggestion: NewNoteSuggestion = create_new_note_suggestion_mock.call_args.kwargs[
                    "new_note_suggestion"
                ]
                assert new_note_suggestion.fields[0].value == field_value

            # Clear editor to prevent dialog that asks for confirmation to discard changes when closing the editor
            add_cards_dialog.editor.cleanup()

    def test_suggestion_button_is_disabled_for_notes_without_ankihub_note_type(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        add_anki_note: AddAnkiNote,
    ):
        editor.setup()
        with anki_session_with_addon_data.profile_loaded():
            anki_note = add_anki_note()
            add_cards_dialog: AddCards = dialogs.open("AddCards", aqt.mw)
            add_cards_dialog.editor.set_note(anki_note)

            self.wait_suggestion_button_ready(qtbot=qtbot, mocker=mocker)

            self.assert_suggestion_button_text(
                qtbot=qtbot,
                addcards=add_cards_dialog,
                expected_text="",
            )
            self.assert_suggestion_button_enabled_status(qtbot=qtbot, addcards=add_cards_dialog, expected_enabled=False)

            # Clear editor to prevent dialog that asks for confirmation to discard changes when closing the editor
            add_cards_dialog.editor.cleanup()

    @pytest.mark.parametrize("is_deleted", [True, False])
    def test_suggestion_button_is_disabled_for_notes_deleted_from_ankihub(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        qtbot: QtBot,
        is_deleted: bool,
    ):
        editor.setup()
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            ah_note = import_ah_note(ah_did=ah_did)
            anki_note = aqt.mw.col.get_note(NoteId(ah_note.anki_nid))

            if is_deleted:
                AnkiHubNote.update(last_update_type=SuggestionType.DELETE.value[0]).where(
                    AnkiHubNote.ankihub_note_id == ah_note.ah_nid
                ).execute()

            add_cards_dialog: AddCards = dialogs.open("AddCards", aqt.mw)
            add_cards_dialog.editor.set_note(anki_note)

            self.wait_suggestion_button_ready(qtbot=qtbot, mocker=mocker)

            self.assert_suggestion_button_text(
                qtbot=qtbot,
                addcards=add_cards_dialog,
                expected_text=AnkiHubCommands.CHANGE.value,
            )
            self.assert_suggestion_button_enabled_status(
                qtbot=qtbot, addcards=add_cards_dialog, expected_enabled=not is_deleted
            )

            # Clear editor to prevent dialog that asks for confirmation to discard changes when closing the editor
            add_cards_dialog.editor.cleanup()

    def test_suggestion_button_enabled_for_existing_note_without_changes(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        qtbot: QtBot,
    ):
        editor.setup()
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            anki_note = aqt.mw.col.get_note(NoteId(import_ah_note(ah_did=ah_did).anki_nid))

            add_cards_dialog = self._open_addcards(anki_note, qtbot, mocker)

            # No edits, but the button stays enabled — clicking opens the dialog,
            # which renders an empty state and lets the user pick Delete. The
            # no-changes gating lives in the dialog, not on the editor button.
            self.assert_suggestion_button_enabled_status(qtbot=qtbot, addcards=add_cards_dialog, expected_enabled=True)
            # Enabled-state tooltip uses the change-note wording (vs the new-note variant).
            self.assert_suggestion_button_tooltip(
                qtbot=qtbot,
                addcards=add_cards_dialog,
                expected_tooltip=_default_suggestion_button_tooltip(is_new_note=False),
            )

            add_cards_dialog.editor.cleanup()

    def test_action_gate_blocks_deleted_note(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        qtbot: QtBot,
    ):
        editor.setup()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "is_logged_in", return_value=True)

            ah_did = install_ah_deck()
            ah_note = import_ah_note(ah_did=ah_did)
            anki_note = aqt.mw.col.get_note(NoteId(ah_note.anki_nid))
            AnkiHubNote.update(last_update_type=SuggestionType.DELETE.value[0]).where(
                AnkiHubNote.ankihub_note_id == ah_note.ah_nid
            ).execute()

            open_dialog_mock = mocker.patch("ankihub.gui.editor.open_suggestion_dialog_for_single_suggestion")
            tooltip_mock = mocker.patch("ankihub.gui.editor.tooltip")

            add_cards_dialog = self._open_addcards(anki_note, qtbot, mocker)

            # The button is visually disabled for deleted notes; the hotkey still
            # fires, so it must short-circuit with the deleted-note tooltip and
            # never open the dialog.
            _on_suggestion_button_press(add_cards_dialog.editor)

            tooltip_mock.assert_called_once_with(NOTE_DELETED_TOOLTIP)
            assert not open_dialog_mock.called

            add_cards_dialog.editor.cleanup()

    def test_new_note_with_empty_first_field_does_not_register_add_callback(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        import_ah_note_type: ImportAHNoteType,
        qtbot: QtBot,
    ):
        editor.setup()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "is_logged_in", return_value=True)

            ah_did = install_ah_deck()
            ah_note_type = import_ah_note_type(ah_did=ah_did)
            anki_note = aqt.mw.col.new_note(ah_note_type)  # empty first field

            open_dialog_mock = mocker.patch("ankihub.gui.editor.open_suggestion_dialog_for_single_suggestion")
            tooltip_mock = mocker.patch("ankihub.gui.editor.tooltip")

            add_cards_dialog = self._open_addcards(anki_note, qtbot, mocker)
            assert add_cards_dialog.editor.note.id == 0  # sanity: unsaved new note

            # Pressing Suggest on a new note with an empty first field must bail
            # before add_current_note — otherwise the add fails silently and the
            # add_cards_did_add_note callback leaks onto an unrelated later note.
            _on_suggestion_button_press(add_cards_dialog.editor)

            tooltip_mock.assert_called_once_with("The first field is empty.")
            assert not open_dialog_mock.called

            add_cards_dialog.editor.cleanup()

    @pytest.mark.parametrize("logged_in", [True, False])
    def test_suggestion_action_gate_no_op_for_non_ankihub_note(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        add_anki_note: AddAnkiNote,
        qtbot: QtBot,
        logged_in: bool,
    ):
        editor.setup()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "is_logged_in", return_value=logged_in)

            anki_note = add_anki_note()  # non-AnkiHub note type

            open_dialog_mock = mocker.patch("ankihub.gui.editor.open_suggestion_dialog_for_single_suggestion")
            login_mock = mocker.patch.object(AnkiHubLogin, "display_login")

            add_cards_dialog = self._open_addcards(anki_note, qtbot, mocker)

            # The button is visually disabled for non-AnkiHub notes; the hotkey
            # still fires, but it must be a no-op — even when logged out, since
            # there's no AnkiHub action to authenticate for.
            _on_suggestion_button_press(add_cards_dialog.editor)

            assert not open_dialog_mock.called
            assert not login_mock.called

            add_cards_dialog.editor.cleanup()

    def test_with_note_deleted_on_ankihub(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        mock_suggestion_dialog: MockSuggestionDialog,
    ):
        editor.setup()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "is_logged_in", return_value=True)

            mock_suggestion_dialog(user_cancels=False)

            # Mock the client method to raise an exception with a 404 response
            response = Response()
            response.status_code = 404
            create_change_note_suggestion_mock = mocker.patch.object(
                AnkiHubClient,
                "create_change_note_suggestion",
                side_effect=AnkiHubHTTPError(response=response),
            )

            # Setup a note with some changes to create a change suggestion
            ah_did = install_ah_deck()
            ah_note = import_ah_note(ah_did=ah_did)
            anki_note = aqt.mw.col.get_note(NoteId(ah_note.anki_nid))

            new_field_value = "new field value"
            anki_note["Front"] = new_field_value

            show_error_dialog_mock = mocker.patch("ankihub.gui.suggestion_dialog.show_error_dialog")

            add_cards_dialog: AddCards = dialogs.open("AddCards", aqt.mw)
            add_cards_dialog.editor.set_note(anki_note)
            self.wait_suggestion_button_ready(qtbot=qtbot, mocker=mocker)
            self.click_suggestion_button(add_cards_dialog)

            # Assert that the error dialog was shown with the correct message
            qtbot.wait_until(lambda: show_error_dialog_mock.called)
            assert (
                show_error_dialog_mock.call_args.args[0]
                == "This note has been deleted from AnkiHub. No new suggestions can be made."
            )
            create_change_note_suggestion_mock.assert_called_once()  # sanity check

            # Clear editor to prevent dialog that asks for confirmation to discard changes when closing the editor
            add_cards_dialog.editor.cleanup()

    def _open_addcards(self, anki_note: Note, qtbot: QtBot, mocker: MockerFixture) -> AddCards:
        """Open AddCards with `anki_note`, then wait for the first button refresh."""
        add_cards_dialog: AddCards = dialogs.open("AddCards", aqt.mw)
        add_cards_dialog.editor.set_note(anki_note)
        self.wait_suggestion_button_ready(qtbot=qtbot, mocker=mocker)
        return add_cards_dialog

    def wait_suggestion_button_ready(self, qtbot: QtBot, mocker: MockerFixture) -> None:
        refresh_buttons_spy = mocker.spy(editor, "_refresh_buttons")
        qtbot.wait_until(lambda: refresh_buttons_spy.called)

    def assert_suggestion_button_text(self, qtbot: QtBot, addcards: AddCards, expected_text: str) -> None:
        with qtbot.wait_callback() as callback:
            addcards.editor.web.evalWithCallback(
                f"document.getElementById('{SUGGESTION_BTN_ID}-label').textContent",
                callback,
            )
        callback.assert_called_with(expected_text)

    def assert_suggestion_button_enabled_status(self, qtbot: QtBot, addcards: AddCards, expected_enabled: bool) -> None:
        with qtbot.wait_callback() as callback:
            addcards.editor.web.evalWithCallback(
                f"document.getElementById('{SUGGESTION_BTN_ID}').disabled",
                callback,
            )
        callback.assert_called_with(not expected_enabled)

    def assert_suggestion_button_tooltip(self, qtbot: QtBot, addcards: AddCards, expected_tooltip: str) -> None:
        with qtbot.wait_callback() as callback:
            addcards.editor.web.evalWithCallback(
                f"document.getElementById('{SUGGESTION_BTN_ID}').title",
                callback,
            )
        callback.assert_called_with(expected_tooltip)

    def click_suggestion_button(self, addcards: AddCards) -> None:
        addcards.editor.web.eval(f"document.getElementById('{SUGGESTION_BTN_ID}').click()")


def test_get_note_types_in_deck(anki_session_with_addon_data: AnkiSession):
    anki_session = anki_session_with_addon_data
    with anki_session.profile_loaded():
        with anki_session.deck_installed(SAMPLE_DECK_APKG) as deck_id:
            # test get note types in deck
            note_model_ids = get_note_types_in_deck(DeckId(deck_id))
            # TODO test on a deck that has more than one note type.
            assert len(note_model_ids) == 2
            assert note_model_ids == [1656968697414, 1656968697418]


def test_note_type_contains_field(anki_session_with_addon_data: AnkiSession):
    anki_session = anki_session_with_addon_data
    with anki_session.profile_loaded():
        with anki_session.deck_installed(SAMPLE_DECK_APKG):
            note_type = anki_session.mw.col.models.get(SAMPLE_MODEL_ID)
            assert note_type_contains_field(note_type, SAMPLE_MODEL_ID) is False
            new_field = {"name": ANKIHUB_NOTE_TYPE_FIELD_NAME}
            note_type["flds"].append(new_field)
            assert note_type_contains_field(note_type, ANKIHUB_NOTE_TYPE_FIELD_NAME)
            note_type["flds"].remove(new_field)


def test_modify_note_type(anki_session_with_addon_data: AnkiSession):
    anki_session = anki_session_with_addon_data
    with anki_session.profile_loaded():
        with anki_session.deck_installed(SAMPLE_DECK_APKG):
            note_type = anki_session.mw.col.models.by_name("Basic")
            original_note_type = copy.deepcopy(note_type)
            original_note_template = original_note_type["tmpls"][0]["afmt"]
            note_type = modified_note_type(note_type)
            modified_template = note_type["tmpls"][0]["afmt"]
            # # TODO Make more precise assertions.
            assert ANKIHUB_NOTE_TYPE_FIELD_NAME in modified_template
            assert original_note_template != modified_template


def test_create_collaborative_deck_and_upload(
    anki_session_with_addon_data: AnkiSession,
    mocker: MockerFixture,
    next_deterministic_uuid: Callable[[], uuid.UUID],
):
    with anki_session_with_addon_data.profile_loaded():
        mw = anki_session_with_addon_data.mw

        # create a new deck with one note
        deck_name = "New Deck"
        mw.col.decks.add_normal_deck_with_name(deck_name)
        anki_did = mw.col.decks.id_for_name(deck_name)

        note = mw.col.new_note(mw.col.models.by_name("Basic"))
        note["Front"] = "front"
        note["Back"] = "back"
        mw.col.add_note(note, anki_did)

        # upload deck
        ah_did = next_deterministic_uuid()
        ah_nid = next_deterministic_uuid()
        upload_deck_mock = mocker.patch.object(
            AnkiHubClient,
            "upload_deck",
            return_value=ah_did,
        )
        mocker.patch("uuid.uuid4", return_value=ah_nid)
        create_ankihub_deck(deck_name, private=False)

        # re-load note to get updated note.mid
        note.load()

        # check that the client method was called with the correct data
        expected_note_types_data = [mw.col.models.get(note.mid)]
        expected_note_data = NoteInfo(
            ah_nid=ah_nid,
            anki_nid=note.id,
            fields=[
                Field(name="Front", value="front"),
                Field(name="Back", value="back"),
            ],
            tags=[],
            mid=note.mid,
            guid=note.guid,
            last_update_type=None,
        )

        upload_deck_mock.assert_called_once_with(
            deck_name=deck_name,
            notes_data=[expected_note_data],
            note_types_data=expected_note_types_data,
            anki_deck_id=anki_did,
            private=False,
        )

        # check that note data is in db
        assert ankihub_db.note_data(note.id) == expected_note_data

        # check that note mod value is in database
        assert AnkiHubNote.get(AnkiHubNote.anki_note_id == note.id).mod == note.mod


def test_create_collaborative_deck_strips_personally_protected_fields(
    anki_session_with_addon_data: AnkiSession,
    mocker: MockerFixture,
    next_deterministic_uuid: Callable[[], uuid.UUID],
):
    """Data-safety guard: the deck-creation upload must not ship the contents of personally-
    protected fields (those carrying an `AnkiHub_Protect::Field` tag). This pins the
    `to_note_data(include_protected_fields=False)` default that `create_ankihub_deck` relies on —
    a future caller flipping that default would leak local annotations to other subscribers.
    """
    with anki_session_with_addon_data.profile_loaded():
        mw = anki_session_with_addon_data.mw

        deck_name = "Protected Deck"
        mw.col.decks.add_normal_deck_with_name(deck_name)
        anki_did = mw.col.decks.id_for_name(deck_name)

        note = mw.col.new_note(mw.col.models.by_name("Basic"))
        note["Front"] = "front"
        note["Back"] = "secret local annotation"
        note.tags = [f"{TAG_FOR_PROTECTING_FIELDS}::Back"]
        mw.col.add_note(note, anki_did)

        ah_did = next_deterministic_uuid()
        ah_nid = next_deterministic_uuid()
        upload_deck_mock = mocker.patch.object(AnkiHubClient, "upload_deck", return_value=ah_did)
        mocker.patch("uuid.uuid4", return_value=ah_nid)

        create_ankihub_deck(deck_name, private=False)

        (uploaded,) = upload_deck_mock.call_args.kwargs["notes_data"]
        field_names = [f.name for f in uploaded.fields]
        assert "Back" not in field_names  # personally-protected field stripped before upload
        assert "Front" in field_names  # unprotected field still shipped
        assert uploaded.tags == []  # internal protect tag not shipped either


def test_create_note_type(
    anki_session_with_addon_data: AnkiSession,
    install_sample_ah_deck: InstallSampleAHDeck,
    requests_mock: Mocker,
):
    with anki_session_with_addon_data.profile_loaded():
        _, ah_did = install_sample_ah_deck()
        note_type = copy.deepcopy(aqt.mw.col.models.by_name("Basic"))
        note_type["name"] = "New Type"
        note_type["id"] = 0
        note_type = aqt.mw.col.models.get(NotetypeId(aqt.mw.col.models.add_dict(note_type).id))
        expected_data = note_type.copy()
        requests_mock.post(
            f"{config.api_url}/decks/{ah_did}/create-note-type/",
            json=_to_ankihub_note_type(expected_data),
        )
        new_note_type = add_note_type(ah_did, note_type)

        assert new_note_type["id"] in ankihub_db.note_types_for_ankihub_deck(ah_did)


def test_add_note_type_fields(
    anki_session_with_addon_data: AnkiSession,
    install_sample_ah_deck: InstallSampleAHDeck,
    requests_mock: Mocker,
):
    with anki_session_with_addon_data.profile_loaded():
        _, ah_did = install_sample_ah_deck()
        note_type_id = ankihub_db.note_types_for_ankihub_deck(ah_did)[0]
        note_type = aqt.mw.col.models.get(note_type_id)
        for name in ["New1", "New2"]:
            field = aqt.mw.col.models.new_field(name)
            aqt.mw.col.models.add_field(note_type, field)
        aqt.mw.col.models.update_dict(note_type)
        note_type = aqt.mw.col.models.get(note_type_id)
        expected_data = note_type.copy()
        requests_mock.patch(
            f"{config.api_url}/decks/{ah_did}/note-types/{note_type['id']}/",
            status_code=200,
            json=_to_ankihub_note_type(expected_data),
        )
        db_note_type = add_note_type_fields(ah_did, note_type, ["New1"])
        assert ankihub_db.note_type_dict(note_type_id) == db_note_type
        assert "New1" in ankihub_db.note_type_field_names(note_type_id)


@pytest.fixture
def auto_protect_note(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
):
    """Yields (ah_did, note) with the auto-protect per-deck setting on. Use
    within the yielded `profile_loaded` context."""
    with anki_session_with_addon_data.profile_loaded():
        ah_did = install_ah_deck()
        note_info = import_ah_note(ah_did=ah_did)
        config.set_auto_protect_fields_when_edited(ah_did, True)
        nid = ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid)
        yield ah_did, aqt.mw.col.get_note(nid)


class TestAutoProtectFieldsWhenEdited:
    def test_field_is_protected_when_edited(self, auto_protect_note):
        _, note = auto_protect_note
        # Modify the "Front" field so it differs from the AnkiHub stored value
        note["Front"] = "edited value"

        result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)
        assert result is True
        assert f"{TAG_FOR_PROTECTING_FIELDS}::Front" in note.tags
        # Persisted: reload from DB and confirm the tag survives.
        assert f"{TAG_FOR_PROTECTING_FIELDS}::Front" in aqt.mw.col.get_note(note.id).tags

    def test_field_not_protected_when_feature_disabled(self, auto_protect_note):
        ah_did, note = auto_protect_note
        config.set_auto_protect_fields_when_edited(ah_did, False)
        note["Front"] = "edited value"

        result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)
        assert result is False  # changed stays False, no modification made
        assert not any(tag.startswith(TAG_FOR_PROTECTING_FIELDS) for tag in note.tags)

    def test_field_not_double_protected(self, auto_protect_note):
        _, note = auto_protect_note
        # Add protection tag manually and modify field
        note.tags.append(f"{TAG_FOR_PROTECTING_FIELDS}::Front")
        note["Front"] = "edited value"

        # Calling the hook again should not add a duplicate tag
        _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)
        protect_tags = [t for t in note.tags if t.startswith(f"{TAG_FOR_PROTECTING_FIELDS}::Front")]
        assert len(protect_tags) == 1

    def test_globally_protected_field_not_personally_protected(self, auto_protect_note):
        ah_did, note = auto_protect_note
        # Modify the field and set it as globally protected
        note["Front"] = "edited value"
        config.set_globally_protected_fields(ah_did, {note.mid: ["Front"]})

        result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)
        assert result is False  # changed stays False, no modification made
        assert not any(tag.startswith(TAG_FOR_PROTECTING_FIELDS) for tag in note.tags)

    def test_field_matching_ankihub_value_not_protected(self, auto_protect_note):
        _, note = auto_protect_note
        # Field value matches the AnkiHub stored value — no protection should be added
        result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)
        assert result is False
        assert not any(tag.startswith(TAG_FOR_PROTECTING_FIELDS) for tag in note.tags)

    def test_protection_tag_removed_when_field_edited_back_to_ankihub_value(self, auto_protect_note):
        _, note = auto_protect_note
        # Simulate a previously protected field (e.g. from a prior edit)
        note.tags.append(f"{TAG_FOR_PROTECTING_FIELDS}::Front")

        # Field already matches the AnkiHub stored value — protection tag should be removed
        result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)
        assert result is True
        assert f"{TAG_FOR_PROTECTING_FIELDS}::Front" not in note.tags
        assert f"{TAG_FOR_PROTECTING_FIELDS}::Front" not in aqt.mw.col.get_note(note.id).tags

    def test_non_ankihub_note_not_protected(
        self,
        anki_session_with_addon_data: AnkiSession,
        add_anki_note: AddAnkiNote,
    ):
        with anki_session_with_addon_data.profile_loaded():
            note = add_anki_note()
            note["Front"] = "edited value"

            result = _on_field_unfocus_auto_protect(changed=True, note=note, current_field_idx=0)
            assert result is True  # changed stays True
            assert not any(tag.startswith(TAG_FOR_PROTECTING_FIELDS) for tag in note.tags)

    def test_field_not_protected_when_all_fields_already_protected(self, auto_protect_note):
        _, note = auto_protect_note
        note.tags.append(TAG_FOR_PROTECTING_ALL_FIELDS)
        note["Front"] = "edited value"

        result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)
        assert result is False
        assert f"{TAG_FOR_PROTECTING_FIELDS}::Front" not in note.tags

    def test_ankihub_id_field_not_protected(self, auto_protect_note):
        _, note = auto_protect_note
        # Modify the ankihub_id field — it should never be protected
        ankihub_id_idx = note.keys().index("ankihub_id")
        note["ankihub_id"] = "edited value"
        result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=ankihub_id_idx)
        assert result is False
        assert not any(tag.startswith(TAG_FOR_PROTECTING_FIELDS) for tag in note.tags)

    def test_field_not_double_protected_when_lowercase_tag_present(self, auto_protect_note):
        # Anki tags are case-insensitive — a pre-existing lowercase variant should
        # block the hook from appending the canonical-cased duplicate.
        _, note = auto_protect_note
        lowercase_tag = f"{TAG_FOR_PROTECTING_FIELDS}::Front".lower()
        note.tags.append(lowercase_tag)
        note["Front"] = "edited value"

        _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)

        front_tags = [t for t in note.tags if t.lower() == lowercase_tag]
        assert len(front_tags) == 1

    def test_protection_tag_removed_when_lowercase_variant_present(self, auto_protect_note):
        # Removal must succeed even when the existing tag's casing differs from
        # the canonical form (Anki tags are case-insensitive).
        _, note = auto_protect_note
        lowercase_tag = f"{TAG_FOR_PROTECTING_FIELDS}::Front".lower()
        note.tags.append(lowercase_tag)
        # Field already matches the AnkiHub stored value — tag should be removed.

        result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)
        assert result is True
        assert not any(t.lower() == lowercase_tag for t in note.tags)

    def test_field_not_protected_when_lowercase_all_tag_present(self, auto_protect_note):
        # The "All" short-circuit must match a lowercase variant of the tag too.
        _, note = auto_protect_note
        note.tags.append(TAG_FOR_PROTECTING_ALL_FIELDS.lower())
        note["Front"] = "edited value"

        result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)
        assert result is False
        assert f"{TAG_FOR_PROTECTING_FIELDS}::Front" not in note.tags

    def test_field_protected_when_field_missing_from_ah_fields(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
    ):
        # The upsert logic omits empty fields from ah_note.fields. When the field
        # name is missing there, a non-empty local value should be treated as
        # differing from the AnkiHub stored value and trigger protection.
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_info = import_ah_note(
                ah_did=ah_did,
                note_data=NoteInfoFactory.create(
                    fields=[Field(name="Front", value=""), Field(name="Back", value="back-value")],
                ),
            )

            config.set_auto_protect_fields_when_edited(ah_did, True)

            nid = ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid)
            note = aqt.mw.col.get_note(nid)
            note["Front"] = "edited value"

            result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)
            assert result is True
            assert f"{TAG_FOR_PROTECTING_FIELDS}::Front" in note.tags

    def test_locally_added_field_not_protected(self, auto_protect_note):
        # Fields the user added to the note type locally aren't on AnkiHub,
        # so auto-protecting them would just leave orphan tags.
        _, note = auto_protect_note
        # Add a new field to the local note type
        note_type = note.note_type()
        new_field = aqt.mw.col.models.new_field("LocalOnly")
        aqt.mw.col.models.add_field(note_type, new_field)
        aqt.mw.col.models.save(note_type)
        note.load()
        local_field_idx = note.keys().index("LocalOnly")
        note["LocalOnly"] = "edited value"

        result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=local_field_idx)
        assert result is False
        assert not any(tag.startswith(f"{TAG_FOR_PROTECTING_FIELDS}::LocalOnly") for tag in note.tags)

    def test_note_with_non_ankihub_note_type_not_protected(self, auto_protect_note):
        _, note = auto_protect_note
        local_note_type = aqt.mw.col.models.copy(note.note_type())
        change_note_types_of_notes([(note.id, local_note_type["id"])])
        note.load()
        note["Front"] = "edited value"

        result = _on_field_unfocus_auto_protect(changed=False, note=note, current_field_idx=0)
        assert result is False
        assert not any(tag.startswith(TAG_FOR_PROTECTING_FIELDS) for tag in note.tags)


class TestDownloadAndInstallDecks:
    @pytest.mark.qt_no_exception_capture
    @pytest.mark.parametrize(
        "has_subdeck_tags",
        [True, False],
    )
    def test_download_and_install_deck(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mock_download_and_install_deck_dependencies: MockDownloadAndInstallDeckDependencies,
        ankihub_basic_note_type: NotetypeDict,
        has_subdeck_tags: bool,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            deck = DeckFactory.create()
            notes_data = [
                NoteInfoFactory.create(
                    mid=ankihub_basic_note_type["id"],
                    tags=[f"{SUBDECK_TAG}::Deck::Subdeck"] if has_subdeck_tags else [],
                )
            ]
            protected_fields = {ankihub_basic_note_type["id"]: ["Front"]}
            mocks = mock_download_and_install_deck_dependencies(deck, notes_data, ankihub_basic_note_type)
            mocks["get_protected_fields"].return_value = protected_fields

            # Download and install the deck
            with qtbot.wait_callback() as callback:
                download_and_install_decks(
                    [deck.ah_did],
                    on_done=callback,
                    behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                )

            # Assert that the deck was installed
            # ... in the Anki database
            assert deck.anki_did in [x.id for x in aqt.mw.col.decks.all_names_and_ids()]
            assert aqt.mw.col.get_note(NoteId(notes_data[0].anki_nid)) is not None

            # ... in the AnkiHub database
            ankihub_db.ankihub_dids() == [deck.ah_did]
            assert ankihub_db.note_data(NoteId(notes_data[0].anki_nid)) == notes_data[0]

            # ... in the config
            assert config.deck_ids() == [deck.ah_did]
            assert config.deck_config(deck.ah_did).globally_protected_fields == protected_fields

            # Assert that the mocked functions were called
            for name, mock in mocks.items():
                assert mock.call_count == 1, f"Mock {name} was not called once, but {mock.call_count} times"

    def test_exception_is_not_backpropagated_to_caller(
        self, anki_session_with_addon_data: AnkiSession, mocker: MockerFixture
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Mock a function which is called in download_install_decks to raise an exception.
            exception_message = "test exception"

            mocker.patch.object(
                aqt.mw.taskman,
                "with_progress",
                side_effect=Exception(exception_message),
            )

            # Set up the on_done callback
            future: Optional[Future] = None

            def on_done(future_: Future) -> None:
                nonlocal future
                future = future_

            # Call download_and_install_decks. This shouldn't raise an exception.
            download_and_install_decks(ankihub_dids=[], on_done=on_done)

            # Assert that the future contains the exception and that it contains the expected message.
            assert future.exception().args[0] == exception_message

    @pytest.mark.parametrize(
        "response_status_code",
        [404, 500],
    )
    def test_fetching_deck_infos_raises_ankihub_http_error(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        mock_download_and_install_deck_dependencies: MockDownloadAndInstallDeckDependencies,
        ankihub_basic_note_type: NotetypeDict,
        response_status_code: int,
    ):
        with anki_session_with_addon_data.profile_loaded():
            deck = DeckFactory.create()
            notes_data = [NoteInfoFactory.create(mid=ankihub_basic_note_type["id"])]
            mock_download_and_install_deck_dependencies(deck, notes_data, ankihub_basic_note_type)

            response = Response()
            response.status_code = response_status_code
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_by_id",
                side_effect=AnkiHubHTTPError(response=response),
            )

            with qtbot.wait_callback() as callback:
                download_and_install_decks(
                    ankihub_dids=[deck.ah_did],
                    on_done=callback,
                    behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                )

            future: Future = callback.args[0]
            exception = future.exception()
            assert isinstance(exception, DeckDownloadAndInstallError)

            if response_status_code == 404:
                assert isinstance(exception.original_exception, RemoteDeckNotFoundError)
            else:
                assert isinstance(exception.original_exception, AnkiHubHTTPError)

    def test_download_and_install_single_deck_raises_exception(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        mock_download_and_install_deck_dependencies: MockDownloadAndInstallDeckDependencies,
        ankihub_basic_note_type: NotetypeDict,
    ):
        with anki_session_with_addon_data.profile_loaded():
            deck = DeckFactory.create()
            notes_data = [NoteInfoFactory.create(mid=ankihub_basic_note_type["id"])]
            mock_download_and_install_deck_dependencies(deck, notes_data, ankihub_basic_note_type)

            exception_message = "test exception"
            mocker.patch(
                "ankihub.gui.operations.deck_installation._download_and_install_single_deck",
                side_effect=Exception(exception_message),
            )

            with qtbot.wait_callback() as callback:
                download_and_install_decks(
                    ankihub_dids=[deck.ah_did],
                    on_done=callback,
                    behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                )

            future: Future = callback.args[0]
            exception = future.exception()
            assert isinstance(exception, DeckDownloadAndInstallError)
            assert exception.original_exception.args[0] == exception_message

    def test_fsrs_feature_flag_and_recommended_deck_settings(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        mock_download_and_install_deck_dependencies: MockDownloadAndInstallDeckDependencies,
        ankihub_basic_note_type: NotetypeDict,
    ):
        with anki_session_with_addon_data.profile_loaded():
            aqt.mw.col.set_config("fsrs", False)

            # Mock the feature flag and version conditions
            mocker.patch.object(
                config,
                "get_feature_flags",
                return_value={"fsrs_in_recommended_deck_settings": True},
            )
            mocker.patch.object(config, "anking_deck_id", return_value="mock_anking_deck_id")
            mocker.patch(
                "ankihub.gui.operations.deck_installation.ANKI_INT_VERSION",
                MIN_ANKI_VERSION_FOR_FSRS_FEATURES,
            )

            # Mock the `create_or_reset_deck_preset` function
            mock_create_deck_preset = mocker.patch(
                "ankihub.gui.operations.deck_installation.create_or_reset_deck_preset"
            )

            deck = DeckFactory.create(ah_did=config.anking_deck_id)
            notes_data = [NoteInfoFactory.create(mid=ankihub_basic_note_type["id"])]
            mock_download_and_install_deck_dependencies(deck, notes_data, ankihub_basic_note_type)

            # Call the function
            with qtbot.wait_callback() as callback:
                download_and_install_decks(
                    [deck.ah_did],
                    on_done=callback,
                    recommended_deck_settings=True,
                    behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                )

            # Assert that the FSRS configuration was updated
            assert aqt.mw.col.get_config("fsrs") is True

            # Assert that `create_or_reset_deck_preset` was called
            mock_create_deck_preset.assert_called_once()


class TestCheckAndInstallNewDeckSubscriptions:
    def test_one_new_subscription(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        mock_show_dialog_with_cb: MockShowDialogWithCB,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            # Mock confirmation dialog
            mock_show_dialog_with_cb(
                "ankihub.gui.operations.new_deck_subscriptions.show_dialog",
                button_index=1,
            )

            # Mock download and install operation to only call the on_done callback
            download_and_install_decks_mock = mocker.patch(
                "ankihub.gui.operations.new_deck_subscriptions.download_and_install_decks",
                side_effect=lambda *args, on_done, **kwargs: on_done(future_with_result(None)),
            )

            # Call the function with a deck
            deck = DeckFactory.create()
            with qtbot.wait_callback() as callback:
                check_and_install_new_deck_subscriptions(subscribed_decks=[deck], on_done=callback)

            # Assert that the on_done callback was called with a future with a result of None
            assert callback.args[0].result() is None

            # Assert that the mocked functions were called
            assert download_and_install_decks_mock.call_count == 1
            assert download_and_install_decks_mock.call_args[0][0] == [deck.ah_did]

    def test_user_declines(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mock_show_dialog_with_cb: MockShowDialogWithCB,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            # Mock confirmation dialog
            mock_show_dialog_with_cb(
                "ankihub.gui.operations.new_deck_subscriptions.show_dialog",
                button_index=0,
            )

            # Call the function with a deck
            deck = DeckFactory.create()
            with qtbot.wait_callback() as callback:
                check_and_install_new_deck_subscriptions(subscribed_decks=[deck], on_done=callback)

            # Assert that the on_done callback was called with a future with a result of None
            assert callback.args[0].result() is None

    def test_no_new_subscriptions(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            # Call the function with an empty list
            with qtbot.wait_callback() as callback:
                check_and_install_new_deck_subscriptions(subscribed_decks=[], on_done=callback)

            # Assert that the on_done callback was called with a future with a result of None
            assert callback.args[0].result() is None

    def test_confirmation_dialog_raises_exception(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            # Mock confirmation dialog to raise an exception

            message_box_mock = mocker.patch(
                "ankihub.gui.operations.new_deck_subscriptions.show_dialog",
                side_effect=Exception("Something went wrong"),
            )

            # Call the function with a deck
            deck = DeckFactory.create()

            with qtbot.wait_callback() as callback:
                check_and_install_new_deck_subscriptions(subscribed_decks=[deck], on_done=callback)

            # Assert that the on_done callback was called with a future with an exception
            assert callback.args[0].exception() is not None

            # Assert that the mocked functions were called
            assert message_box_mock.call_count == 1

    def test_install_operation_raises_exception(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        mock_show_dialog_with_cb: MockShowDialogWithCB,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            # Mock confirmation dialog
            mock_show_dialog_with_cb(
                "ankihub.gui.operations.new_deck_subscriptions.show_dialog",
                button_index=1,
            )

            # Mock download and install operation to raise an exception
            download_and_install_decks_mock = mocker.patch(
                "ankihub.gui.operations.new_deck_subscriptions.download_and_install_decks",
                side_effect=Exception("Something went wrong"),
            )

            # Call the function with a deck
            deck = DeckFactory.create()
            with qtbot.wait_callback() as callback:
                check_and_install_new_deck_subscriptions(subscribed_decks=[deck], on_done=callback)

            # Assert that the on_done callback was called with a future with an exception
            assert callback.args[0].exception() is not None

            # Assert that the mocked functions were called
            assert download_and_install_decks_mock.call_count == 1


def test_get_deck_by_id(requests_mock: Mocker, next_deterministic_uuid: Callable[[], uuid.UUID]):
    client = AnkiHubClient()
    client.local_media_dir_path_cb = lambda: Path("/tmp/ankihub_media")

    # test get deck by id
    ah_did = next_deterministic_uuid()
    date_time = datetime.now(tz=timezone.utc)
    expected_data = {
        "id": str(ah_did),
        "name": "test",
        "anki_id": 1,
        "csv_last_upload": date_time.strftime(ANKIHUB_DATETIME_FORMAT_STR),
        "csv_notes_filename": "test.csv",
        "media_upload_finished": False,
        "user_relation": "subscriber",
        "has_note_embeddings": False,
    }

    requests_mock.get(f"{config.api_url}/decks/{ah_did}/", json=expected_data)
    deck_info = client.get_deck_by_id(ah_did=ah_did)  # type: ignore
    assert deck_info == Deck(
        ah_did=ah_did,
        anki_did=1,
        name="test",
        csv_last_upload=date_time,
        csv_notes_filename="test.csv",
        media_upload_finished=False,
        user_relation=UserDeckRelation.SUBSCRIBER,
        has_note_embeddings=False,
    )

    # test get deck by id unauthenticated
    requests_mock.get(f"{config.api_url}/decks/{ah_did}/", status_code=403)

    try:
        client.get_deck_by_id(ah_did=ah_did)  # type: ignore
    except AnkiHubHTTPError as e:
        exc = e
    assert exc is not None and exc.response.status_code == 403


@pytest.mark.parametrize("change_tags_to_upper_case", [True, False])
def test_suggest_note_update(
    anki_session_with_addon_data: AnkiSession,
    install_sample_ah_deck: InstallSampleAHDeck,
    mocker: MockerFixture,
    change_tags_to_upper_case: bool,
):
    anki_session = anki_session_with_addon_data
    with anki_session.profile_loaded():
        mw = anki_session.mw

        _, ah_did = install_sample_ah_deck()

        nid = mw.col.find_notes("")[0]
        note = mw.col.get_note(nid)

        # Set up tags on the note
        tags_that_shouldnt_be_sent = [
            # internal and optional tags should be ignored
            *ADDON_INTERNAL_TAGS,
            *ANKI_INTERNAL_TAGS,
            f"{TAG_FOR_OPTIONAL_TAGS}::TAG_GROUP::OptionalTag",
        ]

        note.tags = [
            "stays",
            "removed",
            *tags_that_shouldnt_be_sent,
        ]

        # Update the note in the database to match the note in the collection
        # so that the changes are detected relative to this state of the note.
        ankihub_db.upsert_notes_data(ankihub_did=ah_did, notes_data=[to_note_data(note)])

        # Make some changes to the note
        note["Front"] = "updated"
        note.tags.append("added")
        note.tags.remove("removed")

        if change_tags_to_upper_case:
            # Change the tags to upper case to see if the tag comparison is case-insensitive
            note.tags = [tag.upper() for tag in note.tags]

        # Suggest the changes
        create_change_note_suggestion_mock = mocker.patch.object(
            AnkiHubClient,
            "create_change_note_suggestion",
        )

        suggest_note_update(
            note=note,
            change_type=SuggestionType.NEW_CONTENT,
            comment="test",
            media_upload_cb=mocker.stub(),
        )

        # Check that the correct suggestion was created
        create_change_note_suggestion_mock.assert_called_once_with(
            change_note_suggestion=ChangeNoteSuggestion(
                anki_nid=note.id,
                ah_nid=ankihub_db.ankihub_nid_for_anki_nid(note.id),
                change_type=SuggestionType.NEW_CONTENT,
                fields=[Field(name="Front", value="updated")],
                # Even though the tag comparison is case-insensitive (e.g. the "stays" -> "STAYS" change is not sent),
                # the tags should be sent in the same case as they are in the note when a new tag is added.
                added_tags=["added" if not change_tags_to_upper_case else "ADDED"],
                removed_tags=["removed"],
                comment="test",
            ),
            auto_accept=False,
        )


def test_suggest_new_note(
    anki_session_with_addon_data: AnkiSession,
    mocker: MockerFixture,
    requests_mock: Mocker,
    install_sample_ah_deck: InstallSampleAHDeck,
):
    anki_session = anki_session_with_addon_data
    with anki_session.profile_loaded():
        mw = anki_session.mw

        _, ah_did = install_sample_ah_deck()
        note = mw.col.new_note(mw.col.models.by_name("Basic (Testdeck / user1)"))
        # The first field must be non-empty — server (and the local pre-submit
        # gate in _new_note_suggestion) rejects new-note suggestions otherwise.
        note["Front"] = "front_value"

        adapter = requests_mock.post(
            f"{config.api_url}/decks/{ah_did}/note-suggestion/",
            status_code=201,
        )

        note.tags = [
            "a",
            *ADDON_INTERNAL_TAGS,
            *ANKI_INTERNAL_TAGS,
            f"{TAG_FOR_OPTIONAL_TAGS}::TAG_GROUP::OptionalTag",
        ]
        mw.col.add_note(note, DeckId(1))
        suggest_new_note(
            note=note,
            ankihub_did=ah_did,
            comment="test",
            media_upload_cb=mocker.stub(),
        )

        # ... assert that add-on internal and optional tags were filtered out
        suggestion_data = adapter.last_request.json()  # type: ignore
        assert set(suggestion_data["tags"]) == set(
            [
                "a",
            ]
        )

        # test create change note suggestion unauthenticated
        url = f"{config.api_url}/decks/{ah_did}/note-suggestion/"
        requests_mock.post(
            url,
            status_code=403,
        )

        exc = None
        try:
            suggest_new_note(
                note=note,
                ankihub_did=ah_did,
                comment="test",
                media_upload_cb=mocker.stub(),
            )
        except AnkiHubHTTPError as e:
            exc = e
        assert exc is not None and exc.response.status_code == 403


class TestFieldsToSuggestFilters:
    """Covers the user-controlled filter introduced for the suggestion-dialog overhaul:
    compute_note_diffs + the fields_to_include / tags_to_add / tags_to_remove allowlists.
    """

    def test_diff_changed_fields_includes_personally_protected_fields(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_info = import_ah_note(ah_did=ah_did)
            nid = ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid)
            note = aqt.mw.col.get_note(nid)
            # Personally protect the Front field and edit it. The previous _prepare_fields
            # behavior would have stripped Front from the diff; the dialog needs to see it.
            note.tags.append(f"{TAG_FOR_PROTECTING_FIELDS}::Front")
            note["Front"] = "edited"
            aqt.mw.col.update_note(note)

            diffs = compute_note_diffs([note])
            assert "Front" in diffs[note.id].changed_field_names

    def test_suggest_note_update_user_allowlists_strip_outside_changes(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        mocker: MockerFixture,
    ):
        """`suggest_note_update` honours per-field and per-tag user allowlists,
        stripping anything outside the lists before the API call.
        """
        with anki_session_with_addon_data.profile_loaded():
            _, ah_did = install_sample_ah_deck()
            nid = aqt.mw.col.find_notes("")[0]
            note = aqt.mw.col.get_note(nid)
            note.tags = ["stays", "removed_a", "removed_b"]
            ankihub_db.upsert_notes_data(ankihub_did=ah_did, notes_data=[to_note_data(note)])

            field_names = list(note.keys())
            note[field_names[0]] = "front_updated"
            note[field_names[1]] = "back_updated"
            note.tags = ["stays", "added_a", "added_b"]

            create_mock = mocker.patch.object(AnkiHubClient, "create_change_note_suggestion")

            suggest_note_update(
                note=note,
                change_type=SuggestionType.NEW_CONTENT,
                comment="test",
                media_upload_cb=mocker.stub(),
                filters=PerNoteFilters(
                    fields_to_include=[field_names[0]],
                    tags_to_add=["added_a"],
                    tags_to_remove=["removed_a"],
                ),
            )

            sent = create_mock.call_args.kwargs["change_note_suggestion"]
            assert [f.name for f in sent.fields] == [field_names[0]]
            assert sent.added_tags == ["added_a"]
            assert sent.removed_tags == ["removed_a"]

    def test_widget_populates_for_new_note_candidates(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note_type: ImportAHNoteType,
        add_anki_note: AddAnkiNote,
    ):
        """New-note candidates (no AH DB row) populate the widget with all non-empty
        fields and all current tags — parent spec edit 2026-05-18: the section
        appears for every change type except DELETE, new-note included.

        Also pins down that internal `AnkiHub_Protect::*` tags don't surface as
        `+ tag` checkboxes (`_prepare_tags` strips them).
        """
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_type = import_ah_note_type(ah_did=ah_did)
            note = add_anki_note(note_type=note_type)
            note["Front"] = "front_value"
            # leave "Back" empty
            note.tags = ["alpha", f"{TAG_FOR_PROTECTING_FIELDS}::Front", "beta"]
            aqt.mw.col.update_note(note)

            widget = IncludeInSuggestionWidget(notes=[note], note_diffs=compute_note_diffs([note]))

            field_checkboxes = widget._field_checkboxes[NotetypeId(note.mid)]
            assert "Front" in field_checkboxes
            assert "Back" not in field_checkboxes  # empty field skipped
            assert set(widget._added_tag_boxes.keys()) == {"alpha", "beta"}  # protect tag stripped
            assert widget._removed_tag_boxes == {}  # no AH baseline → nothing to remove

            # First field is server-required for new-note suggestions, so the widget locks
            # its checkbox: checked + disabled + tooltip explaining why.
            front_cb = field_checkboxes["Front"]
            assert front_cb.isChecked()
            assert not front_cb.isEnabled()
            assert "first field is required" in front_cb.toolTip().lower()

    def test_widget_shows_empty_state_when_no_changes(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
    ):
        """An existing AnkiHub note with no edits and no tag changes renders the
        empty state: no field/tag checkboxes, the subtitle switches to the
        empty-state copy, the warning message shows, the counter reads 0/0, and
        there's nothing selected (so the dialog's OK button stays disabled)."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note = aqt.mw.col.get_note(NoteId(import_ah_note(ah_did=ah_did).anki_nid))

            widget = IncludeInSuggestionWidget(notes=[note], note_diffs=compute_note_diffs([note]))

            assert widget._field_checkboxes == {}
            assert widget._added_tag_boxes == {}
            assert widget._removed_tag_boxes == {}
            assert not widget.has_any_selection()
            assert widget._subtitle.text() == EMPTY_STATE_SUBTITLE
            assert widget._counter_label.text() == "0/0"
            label_texts = [label.text() for label in widget.findChildren(QLabel)]
            assert EMPTY_STATE_TITLE in label_texts
            # The empty state renders in the frame, not the (hidden) scroll area —
            # a word-wrapped label in a resizable scroll area squashes when short.
            assert widget._scroll.isHidden()

    def test_suggest_new_note_bulk_per_mid_filters(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note_type: ImportAHNoteType,
        add_anki_note: AddAnkiNote,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        """Bulk new-note: per-mid allowlists from the dialog selection thread
        through `_suggestions_for_notes` into each `_new_note_suggestion`.
        """
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_type = import_ah_note_type(ah_did=ah_did)
            note = add_anki_note(note_type=note_type)
            note["Front"] = "front_value"
            note["Back"] = "back_value"
            note.tags = ["alpha", "beta"]
            aqt.mw.col.update_note(note)

            mocker.patch("uuid.uuid4", return_value=next_deterministic_uuid())
            bulk_mock = mocker.patch.object(AnkiHubClient, "create_suggestions_in_bulk", return_value={})

            suggest_notes_in_bulk(
                ankihub_did=ah_did,
                notes=[note],
                auto_accept=False,
                change_type=SuggestionType.NEW_CONTENT,
                comment="test",
                media_upload_cb=mocker.stub(),
                filters=BulkSuggestionFilters(
                    fields_to_include_by_mid={NotetypeId(note.mid): ["Front"]},
                    tags_to_add=["alpha"],
                ),
            )

            sent = bulk_mock.call_args.kwargs["new_note_suggestions"][0]
            assert [f.name for f in sent.fields] == ["Front"]
            assert sent.tags == ["alpha"]

    def test_bulk_new_note_skipped_when_mid_missing_from_allowlist(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note_type: ImportAHNoteType,
        add_anki_note: AddAnkiNote,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        """When `fields_to_include_by_mid` is provided but doesn't cover a
        note's mid (e.g., the widget rendered no section for it because every
        edit was globally-protected), `for_mid` returns an empty allowlist
        rather than 'no filter'. Result: no fields ship, the new-note
        suggestion is dropped client-side.
        """
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_type = import_ah_note_type(ah_did=ah_did)
            note = add_anki_note(note_type=note_type)
            note["Front"] = "front_value"
            note["Back"] = "back_value"
            aqt.mw.col.update_note(note)

            mocker.patch("uuid.uuid4", return_value=next_deterministic_uuid())
            bulk_mock = mocker.patch.object(AnkiHubClient, "create_suggestions_in_bulk", return_value={})

            suggest_notes_in_bulk(
                ankihub_did=ah_did,
                notes=[note],
                auto_accept=False,
                change_type=SuggestionType.NEW_CONTENT,
                comment="test",
                media_upload_cb=mocker.stub(),
                filters=BulkSuggestionFilters(
                    # Allowlist is provided but doesn't cover this mid → for_mid
                    # returns an empty allowlist → no fields pass through.
                    fields_to_include_by_mid={NotetypeId(99999): ["does-not-matter"]},
                ),
            )

            # No suggestion submitted: the empty allowlist excludes every
            # field, so _new_note_suggestion returns None.
            bulk_mock.assert_not_called()

    def test_dialog_filters_globally_protected_fields_from_config_cache(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
    ):
        """End-to-end seam: `config.set_globally_protected_fields` →
        `open_suggestion_dialog_for_single_suggestion` → `SuggestionDialog`
        receives the `{NotetypeId: Set[str]}` kwarg the widget consumes.
        Catches the helper's coercion AND the dialog's plumbing of the kwarg.
        """
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_info = import_ah_note(ah_did=ah_did)
            mid = note_info.mid

            nid = ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid)
            note = aqt.mw.col.get_note(nid)
            note["Front"] = "front_edit"
            note["Back"] = "back_edit"
            aqt.mw.col.update_note(note)

            config.set_globally_protected_fields(ah_did, {mid: ["Front"]})

            dialog_mock = mocker.patch("ankihub.gui.suggestion_dialog.SuggestionDialog")
            open_suggestion_dialog_for_single_suggestion(note=note, parent=None)

            dialog_mock.assert_called_once()
            kwargs = dialog_mock.call_args.kwargs
            assert kwargs["globally_protected_fields_by_mid"] == {NotetypeId(mid): {"Front"}}

    @pytest.mark.parametrize(
        "preselected_change_type,expects_toast",
        [
            # Generic "Bulk suggest notes" over unchanged notes → empty-state toast.
            (None, True),
            # "Suggest to delete note" preselects DELETE → dialog opens (delete doesn't need changes).
            (SuggestionType.DELETE, False),
        ],
    )
    def test_bulk_suggest_empty_state_gate(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
        preselected_change_type: Optional[SuggestionType],
        expects_toast: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_info = import_ah_note(ah_did=ah_did)
            nid = ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid)

            toast_mock = mocker.patch("ankihub.gui.suggestion_dialog.show_tooltip")
            dialog_mock = mocker.patch("ankihub.gui.suggestion_dialog.SuggestionDialog")

            open_suggestion_dialog_for_bulk_suggestion(
                anki_nids=[nid], parent=None, preselected_change_type=preselected_change_type
            )

            if expects_toast:
                toast_mock.assert_called_once()
                assert "no changes" in toast_mock.call_args[0][0].lower()
                dialog_mock.assert_not_called()
            else:
                toast_mock.assert_not_called()
                dialog_mock.assert_called_once()

    def test_any_suggestible_from_diffs_by_change_type(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        add_anki_note: AddAnkiNote,
    ):
        """The bulk-gate helper must agree with the submit-path classification.

        - DELETE only passes for existing-and-not-deleted AH notes.
        - NEW_CONTENT / UPDATED_CONTENT (and None, since the browser's generic
          "Bulk suggest notes" menu preselects None and is for changes) pass
          for new-note candidates or notes with field/tag edits.
        """
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_info = import_ah_note(ah_did=ah_did)
            mid = note_info.mid
            existing_nid = ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid)
            existing_unchanged = aqt.mw.col.get_note(existing_nid)
            # A second AnkiHub note we'll then mark deleted-on-remote.
            deleted_info = import_ah_note(ah_did=ah_did)
            deleted_nid = ankihub_db.anki_nid_for_ankihub_nid(deleted_info.ah_nid)
            AnkiHubNote.update(last_update_type=SuggestionType.DELETE.value[0]).where(
                AnkiHubNote.ankihub_note_id == deleted_info.ah_nid
            ).execute()
            deleted_note = aqt.mw.col.get_note(deleted_nid)
            # A note Anki knows about that has no AH DB row at all → new-note candidate.
            new_note = add_anki_note(
                note_type=aqt.mw.col.models.get(NotetypeId(mid)),
            )

            def is_suggestible(notes: List[Note], change_type: Optional[SuggestionType]) -> bool:
                return any_suggestible_from_diffs(notes, compute_note_diffs(notes), change_type, {})

            # DELETE: only the existing-and-not-deleted note qualifies.
            assert is_suggestible([existing_unchanged], SuggestionType.DELETE)
            assert not is_suggestible([deleted_note], SuggestionType.DELETE)
            assert not is_suggestible([new_note], SuggestionType.DELETE)

            # NEW_CONTENT on an unchanged existing note → no changes, no.
            assert not is_suggestible([existing_unchanged], SuggestionType.NEW_CONTENT)
            # NEW_CONTENT on a brand-new note → new-note candidate, yes.
            assert is_suggestible([new_note], SuggestionType.NEW_CONTENT)

            # None (the browser's generic "Bulk suggest notes" menu) behaves like
            # NEW_CONTENT/UPDATED_CONTENT — gated on changes vs. local AH DB.
            assert not is_suggestible([existing_unchanged], None)
            assert is_suggestible([new_note], None)
            assert not is_suggestible([deleted_note], None)

            # New-note candidate whose only non-empty fields are all globally-protected,
            # with no tags → not suggestible. (Otherwise the dialog would open with an
            # empty "Select fields to include" panel that the user can't submit from.)
            new_note_protected = add_anki_note(note_type=aqt.mw.col.models.get(NotetypeId(mid)))
            first_field_name = new_note_protected.note_type()["flds"][0]["name"]
            assert not any_suggestible_from_diffs(
                [new_note_protected],
                compute_note_diffs([new_note_protected]),
                SuggestionType.NEW_CONTENT,
                {NotetypeId(mid): {first_field_name}},
            )

            # New-note candidate where the server-required first field is globally-protected
            # but a second field has content → still not suggestible. The widget would render
            # the second field as selectable but `_new_note_suggestion` rejects on the empty
            # first field, so the submit silently drops.
            new_note_first_protected = add_anki_note(note_type=aqt.mw.col.models.get(NotetypeId(mid)))
            field_names = list(new_note_first_protected.keys())
            new_note_first_protected[field_names[1]] = "back content"
            aqt.mw.col.update_note(new_note_first_protected)
            assert not any_suggestible_from_diffs(
                [new_note_first_protected],
                compute_note_diffs([new_note_first_protected]),
                SuggestionType.NEW_CONTENT,
                {NotetypeId(mid): {field_names[0]}},
            )

    def test_dialog_save_deselections_merges_with_prior(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
    ):
        """A field deselected in a prior session should stay deselected even when it's not
        shown in the current widget (because the user hasn't edited it this time). Re-checking
        a field explicitly clears its deselection. The dialog snapshots priors at construction
        and merges them with the widget's current state on accept.
        """
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_info = import_ah_note(ah_did=ah_did)
            mid = note_info.mid

            # Prior session: user deselected "Back" for this mid AND deselected fields
            # under an unrelated mid that isn't in today's batch. The unrelated mid's
            # prior must survive untouched — `_save_deselections` only writes back mids
            # whose fields the widget actually rendered.
            other_mid = mid + 999_999
            config.set_last_deselected_fields(ah_did, mid, ["Back"])
            config.set_last_deselected_fields(ah_did, other_mid, ["Stale"])

            # Current session: only "Front" is edited (Back isn't shown in the widget).
            nid = ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid)
            note = aqt.mw.col.get_note(nid)
            note["Front"] = "edited"
            aqt.mw.col.update_note(note)

            def build_dialog() -> SuggestionDialog:
                return SuggestionDialog(
                    is_new_note_suggestion=False,
                    is_for_anking_deck=False,
                    can_submit_without_review=False,
                    added_new_media=False,
                    callback=lambda _meta: None,
                    notes=[note],
                    note_diffs=compute_note_diffs([note]),
                    ah_did=ah_did,
                )

            # Session 1: open dialog, deselect Front, save. Prior Back deselection must survive.
            dialog = build_dialog()
            assert "Back" not in dialog._fields_widget._field_checkboxes[NotetypeId(mid)]
            dialog._fields_widget._field_checkboxes[NotetypeId(mid)]["Front"].setChecked(False)
            dialog._save_deselections()
            assert sorted(config.last_deselected_fields(ah_did, mid)) == ["Back", "Front"]

            # Session 2: open a fresh dialog so the construction-time snapshot is `{"Back", "Front"}`.
            # Re-check Front and save — Front's persisted deselection should clear; Back stays.
            dialog = build_dialog()
            dialog._fields_widget._field_checkboxes[NotetypeId(mid)]["Front"].setChecked(True)
            dialog._save_deselections()
            assert config.last_deselected_fields(ah_did, mid) == ["Back"]

            # And `other_mid`'s prior is untouched throughout — neither session rendered fields
            # under it, so `_save_deselections` never wrote it back.
            assert config.last_deselected_fields(ah_did, other_mid) == ["Stale"]


class TestSuggestNotesInBulk:
    def test_new_note_suggestion(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        import_ah_note_type: ImportAHNoteType,
        add_anki_note: AddAnkiNote,
    ):
        bulk_suggestions_method_mock = mocker.patch.object(AnkiHubClient, "create_suggestions_in_bulk")
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            # Add a new note where the note type has an extra local field which should be ignored
            note_type = import_ah_note_type(ah_did=ah_did)
            add_field_to_local_note_type(note_type=note_type, field_name="New Field", position=1)

            new_note = add_anki_note(note_type=note_type)
            new_note["Front"] = "front"
            new_note["New Field"] = "new_field"

            ah_nid = next_deterministic_uuid()
            mocker.patch("uuid.uuid4", return_value=ah_nid)

            result = suggest_notes_in_bulk(
                ankihub_did=ah_did,
                notes=[new_note],
                auto_accept=False,
                change_type=SuggestionType.NEW_CONTENT,
                comment="test",
                media_upload_cb=mocker.stub(),
                # No filters → suggest everything the diff found. The empty "Back" and the
                # local "New Field" aren't part of the diff, so only "Front" ships.
            )

            assert bulk_suggestions_method_mock.call_count == 1
            assert bulk_suggestions_method_mock.call_args.kwargs == {
                "new_note_suggestions": [
                    NewNoteSuggestion(
                        ah_nid=ah_nid,
                        anki_nid=new_note.id,
                        fields=[
                            Field(name="Front", value="front"),
                        ],
                        tags=[],
                        guid=new_note.guid,
                        comment="test",
                        ah_did=ah_did,
                        note_type_name=note_type["name"],
                        anki_note_type_id=note_type["id"],
                    ),
                ],
                "change_note_suggestions": [],
                "auto_accept": False,
            }
            assert result.new_note_suggestions_count == 1
            assert result.change_note_suggestions_count == 0
            assert len(result.errors_by_nid) == 0

    @pytest.mark.parametrize("conflict_is_deleted", [False, True])
    def test_new_note_already_in_deck_is_surfaced_for_resubmit(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        import_ah_note_type: ImportAHNoteType,
        add_anki_note: AddAnkiNote,
        conflict_is_deleted: bool,
    ):
        """A new-note suggestion rejected with the duplicate-anki_id error becomes a
        resubmittable "already in this deck" entry; a soft-deleted conflict
        is routed to the deleted-on-AnkiHub category instead."""
        conflicting_ah_nid = next_deterministic_uuid()
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_type = import_ah_note_type(ah_did=ah_did)
            new_note = add_anki_note(note_type=note_type)

            mocker.patch.object(
                AnkiHubClient,
                "create_suggestions_in_bulk",
                return_value={
                    new_note.id: {
                        "non_field_errors": [ANKIHUB_DUPLICATE_ANKI_ID_ERROR],
                        "conflicting_ankihub_id": [str(conflicting_ah_nid)],
                        "conflicting_note_deleted": ["True" if conflict_is_deleted else "False"],
                    }
                },
            )

            result = suggest_notes_in_bulk(
                ankihub_did=ah_did,
                notes=[new_note],
                auto_accept=False,
                change_type=SuggestionType.NEW_CONTENT,
                comment="test",
                media_upload_cb=mocker.stub(),
            )

            if conflict_is_deleted:
                assert result.already_in_deck_by_nid == {}
                assert ANKIHUB_NOTE_DOES_NOT_EXIST_ERROR in str(result.errors_by_nid[new_note.id])
            else:
                assert set(result.already_in_deck_by_nid) == {new_note.id}
                conflict = result.already_in_deck_by_nid[new_note.id]
                assert conflict.conflicting_ah_nid == conflicting_ah_nid
                assert conflict.new_note_suggestion.anki_nid == new_note.id
                # the error stays in errors_by_nid so it counts as failed
                assert new_note.id in result.errors_by_nid

    def test_single_resubmit_uses_db_renamed_media_not_stale_in_memory_note(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        import_ah_note_type: ImportAHNoteType,
        add_anki_note: AddAnkiNote,
    ):
        """The failed new-note submit renames media in the DB only (raw SQL), leaving the
        caller's in-memory note stale. The single resubmit must reload the note so the
        change suggestion carries the uploaded (hashed) media name, not the original."""
        conflicting_ah_nid = next_deterministic_uuid()
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_type = import_ah_note_type(ah_did=ah_did)
            note = add_anki_note(note_type=note_type)

            note.fields[0] = 'Q <img src="original.jpg">'
            aqt.mw.col.update_note(note)

            # Simulate the failed new-note submit's DB-only media rename.
            aqt.mw.col.db.execute("UPDATE notes SET flds = REPLACE(flds, ?, ?)", "original.jpg", "hashed.jpg")
            aqt.mw.col.save()
            # `note` (in memory) is now stale: it still references original.jpg.
            assert "original.jpg" in note.fields[0]

            create_mock = mocker.patch.object(AnkiHubClient, "create_change_note_suggestion")

            result = resubmit_new_note_as_change_suggestion(
                note=note,
                ah_did=ah_did,
                conflicting_ah_nid=conflicting_ah_nid,
                change_type=SuggestionType.UPDATED_CONTENT,
                comment="test",
            )

            assert result == ChangeSuggestionResult.SUCCESS
            change_note_suggestion = create_mock.call_args.kwargs["change_note_suggestion"]
            joined_fields = " ".join(field.value for field in change_note_suggestion.fields)
            assert "hashed.jpg" in joined_fields
            assert "original.jpg" not in joined_fields

    def test_bulk_new_notes_dont_ship_field_empty_on_that_note(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        import_ah_note_type: ImportAHNoteType,
        add_anki_note: AddAnkiNote,
    ):
        """Two new notes of the same note type: "Back" is non-empty on the first, so the
        widget allowlists it for the mid (selections aggregate per note type). It must NOT
        ship as an empty field on the second note where it's blank — `changed_fields` for a
        new note is its non-empty fields, so the empty "Back" never ships."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_type = import_ah_note_type(ah_did=ah_did)

            note_with_back = add_anki_note(note_type=note_type)
            note_with_back["Front"] = "front_1"
            note_with_back["Back"] = "back_1"
            note_without_back = add_anki_note(note_type=note_type)
            note_without_back["Front"] = "front_2"
            note_without_back["Back"] = ""
            aqt.mw.col.update_note(note_with_back)
            aqt.mw.col.update_note(note_without_back)

            mocker.patch("uuid.uuid4", side_effect=[next_deterministic_uuid() for _ in range(2)])
            bulk_mock = mocker.patch.object(AnkiHubClient, "create_suggestions_in_bulk", return_value={})

            # Per-mid allowlist contains both fields (the widget's aggregated selection).
            suggest_notes_in_bulk(
                ankihub_did=ah_did,
                notes=[note_with_back, note_without_back],
                auto_accept=False,
                change_type=SuggestionType.NEW_CONTENT,
                comment="test",
                media_upload_cb=mocker.stub(),
                filters=BulkSuggestionFilters(
                    fields_to_include_by_mid={NotetypeId(note_type["id"]): ["Front", "Back"]}
                ),
            )

            sent_by_nid = {s.anki_nid: s for s in bulk_mock.call_args.kwargs["new_note_suggestions"]}
            assert [f.name for f in sent_by_nid[note_with_back.id].fields] == ["Front", "Back"]
            # The note with an empty Back ships only Front — no empty field.
            assert [f.name for f in sent_by_nid[note_without_back.id].fields] == ["Front"]

    def test_ah_db_note_readers_agree_about_deleted_notes(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
    ):
        """The media step reads note data through the batched `notes_data_for_anki_nids`
        rather than a per-note `note_data` loop. That swap is only sound while the two
        agree about deleted rows; if they diverge the outgoing media-name set changes
        silently, so pin the agreement here.
        """
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_info = import_ah_note(ah_did=ah_did)
            nid = ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid)

            assert ankihub_db.note_data(nid) is not None
            assert [note.anki_nid for note in ankihub_db.notes_data_for_anki_nids([nid])] == [nid]

            AnkiHubNote.update(last_update_type=SuggestionType.DELETE.value[0]).where(
                AnkiHubNote.anki_note_id == nid
            ).execute()

            assert ankihub_db.note_data(nid) is None
            assert ankihub_db.notes_data_for_anki_nids([nid]) == []

    def test_bulk_submit_does_not_read_the_ah_db_per_note(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        import_ah_note_type: ImportAHNoteType,
        import_ah_note: ImportAHNote,
        add_anki_note: AddAnkiNote,
    ):
        """Submitting reads the AnkiHub DB per batch and per note type, never per note.

        Counts queries at the peewee layer rather than spying on particular reader
        methods, so a per-note read reintroduced through any helper is caught, not just
        a return to the specific one this was written against. Asserting the count
        doesn't grow with the note count rather than pinning an exact number keeps it
        robust to unrelated changes in the submit path. At the 2000-note bulk cap a
        per-note read costs thousands of queries and no other test would notice.
        """
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_type = import_ah_note_type(ah_did=ah_did)
            mid = NotetypeId(note_type["id"])
            mocker.patch.object(AnkiHubClient, "create_suggestions_in_bulk", return_value={})
            query_spy = mocker.spy(ankihub_db.db, "execute_sql")

            def ah_db_queries_for_submitting(note_count: int) -> int:
                # Both suggestion kinds: the media step runs over each list separately.
                notes = []
                for i in range(note_count):
                    new_note = add_anki_note(note_type=note_type)
                    new_note["Front"] = f"new_{note_count}_{i}"
                    aqt.mw.col.update_note(new_note)
                    notes.append(new_note)

                    note_info = import_ah_note(ah_did=ah_did, mid=mid)
                    changed_note = aqt.mw.col.get_note(ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid))
                    changed_note["Front"] = f"changed_{note_count}_{i}"
                    aqt.mw.col.update_note(changed_note)
                    notes.append(changed_note)

                mocker.patch("uuid.uuid4", side_effect=[next_deterministic_uuid() for _ in range(note_count)])
                query_spy.reset_mock()

                suggest_notes_in_bulk(
                    ankihub_did=ah_did,
                    notes=notes,
                    auto_accept=False,
                    change_type=SuggestionType.NEW_CONTENT,
                    comment="test",
                    media_upload_cb=mocker.stub(),
                )
                return query_spy.call_count

            assert ah_db_queries_for_submitting(2) == ah_db_queries_for_submitting(6)

    def test_bulk_delete_reports_no_changes_for_notes_not_yet_on_ankihub(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        import_ah_note_type: ImportAHNoteType,
        add_anki_note: AddAnkiNote,
    ):
        """The field-selection widget is hidden for DELETE, so the dialog submits an empty
        selection. A note not yet on AnkiHub then ships nothing and is reported as having
        no changes, instead of being submitted as a *new-note* suggestion in answer to a
        delete request. `is_suggestible` already holds that a new note is not
        DELETE-suggestible; this pins the submit path to agree.
        """
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_type = import_ah_note_type(ah_did=ah_did)

            note_info = import_ah_note(ah_did=ah_did, mid=NotetypeId(note_type["id"]))
            existing_note = aqt.mw.col.get_note(ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid))
            new_note = add_anki_note(note_type=note_type)
            new_note["Front"] = "not on ankihub yet"
            aqt.mw.col.update_note(new_note)

            bulk_mock = mocker.patch.object(AnkiHubClient, "create_suggestions_in_bulk", return_value={})

            result = suggest_notes_in_bulk(
                ankihub_did=ah_did,
                notes=[existing_note, new_note],
                auto_accept=False,
                change_type=SuggestionType.DELETE,
                comment="test",
                media_upload_cb=mocker.stub(),
                # What the dialog passes for DELETE, where the widget offers no choices.
                filters=BulkSuggestionFilters.none_selected(),
            )

            sent = bulk_mock.call_args.kwargs
            assert [s.anki_nid for s in sent["change_note_suggestions"]] == [existing_note.id]
            assert sent["new_note_suggestions"] == []
            assert ANKIHUB_NO_CHANGE_ERROR in str(result.errors_by_nid[new_note.id])

    @pytest.mark.parametrize(
        "note_has_changes, note_is_marked_as_deleted",
        [
            (True, True),
            (True, False),
            (False, True),
            (False, False),
        ],
    )
    def test_change_note_suggestion(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        note_has_changes: bool,
        note_is_marked_as_deleted: bool,
    ):
        bulk_suggestions_method_mock = mocker.patch.object(AnkiHubClient, "create_suggestions_in_bulk")
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            ah_note = import_ah_note(ah_did=ah_did)

            # Update note type to add an extra local field which should be ignored
            note_type = aqt.mw.col.models.get(NotetypeId(ah_note.mid))
            add_field_to_local_note_type(note_type=note_type, field_name="New Field", position=1)

            changed_note = aqt.mw.col.get_note(NoteId(ah_note.anki_nid))

            if note_has_changes:
                changed_note["Front"] = "new front"
                changed_note["New Field"] = "new_field"
                changed_note.tags += ["test"]
                changed_note.flush()

            if note_is_marked_as_deleted:
                AnkiHubNote.update(last_update_type=SuggestionType.DELETE.value[0]).where(
                    AnkiHubNote.anki_note_id == changed_note.id
                ).execute()

            result = suggest_notes_in_bulk(
                ankihub_did=ah_did,
                notes=[changed_note],
                auto_accept=False,
                change_type=SuggestionType.NEW_CONTENT,
                comment="test",
                media_upload_cb=mocker.stub(),
                # No filters → suggest everything the diff found (local "New Field" isn't on AnkiHub).
            )

            if note_has_changes and not note_is_marked_as_deleted:
                assert bulk_suggestions_method_mock.call_count == 1
                assert bulk_suggestions_method_mock.call_args.kwargs == {
                    "change_note_suggestions": [
                        ChangeNoteSuggestion(
                            ah_nid=ah_note.ah_nid,
                            anki_nid=changed_note.id,
                            fields=[
                                Field(
                                    name="Front",
                                    value="new front",
                                ),
                            ],
                            added_tags=["test"],
                            removed_tags=[],
                            comment="test",
                            change_type=SuggestionType.NEW_CONTENT,
                        ),
                    ],
                    "new_note_suggestions": [],
                    "auto_accept": False,
                }
                assert result == BulkNoteSuggestionsResult(
                    new_note_suggestions_count=0,
                    change_note_suggestions_count=1,
                    errors_by_nid={},
                )
            else:
                assert bulk_suggestions_method_mock.call_count == 0
                assert result.change_note_suggestions_count == 0
                assert result.new_note_suggestions_count == 0
                assert len(result.errors_by_nid) == 1
                if note_is_marked_as_deleted:
                    assert ANKIHUB_NOTE_DOES_NOT_EXIST_ERROR in str(result.errors_by_nid[changed_note.id])
                else:
                    assert ANKIHUB_NO_CHANGE_ERROR in str(result.errors_by_nid[changed_note.id])

    @pytest.mark.parametrize(
        "is_new_note",
        [True, False],
    )
    def test_note_with_empty_first_field_is_excluded(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        import_ah_note_type: ImportAHNoteType,
        import_ah_note: ImportAHNote,
        add_anki_note: AddAnkiNote,
        is_new_note: bool,
    ):
        """Test that notes with empty first field are excluded from bulk suggestions."""
        bulk_suggestions_method_mock = mocker.patch.object(AnkiHubClient, "create_suggestions_in_bulk")
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            if is_new_note:
                note_type = import_ah_note_type(ah_did=ah_did)
                note = add_anki_note(note_type=note_type)
            else:
                ah_note = import_ah_note(ah_did=ah_did)
                note = aqt.mw.col.get_note(NoteId(ah_note.anki_nid))

            # Set the first field to empty
            note.fields[0] = ""
            aqt.mw.col.update_note(note)

            result = suggest_notes_in_bulk(
                ankihub_did=ah_did,
                notes=[note],
                auto_accept=False,
                change_type=SuggestionType.NEW_CONTENT,
                comment="test",
                media_upload_cb=mocker.stub(),
            )

            # The note should not be sent to the API
            assert bulk_suggestions_method_mock.call_count == 0
            assert result.change_note_suggestions_count == 0
            assert result.new_note_suggestions_count == 0
            assert len(result.errors_by_nid) == 1
            assert ANKIHUB_EMPTY_FIRST_FIELD_ERROR in str(result.errors_by_nid[note.id])

    def test_has_empty_first_field(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note_type: ImportAHNoteType,
        add_anki_note: AddAnkiNote,
    ):
        """Markup-only/whitespace first fields count as empty (a plain `.strip()`
        would miss "<br>"/"&nbsp;"); text or embedded media counts as content."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note = add_anki_note(note_type=import_ah_note_type(ah_did=ah_did))

            for empty_value in ("", "   ", "<br>", "<div></div>", "&nbsp;"):
                note["Front"] = empty_value
                assert has_empty_first_field(note), f"expected empty: {empty_value!r}"

            for content_value in ("real content", "x", '<img src="x.jpg">', "[sound:a.mp3]"):
                note["Front"] = content_value
                assert not has_empty_first_field(note), f"expected non-empty: {content_value!r}"

    def test_suggestion_for_multiple_notes(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        install_ah_deck: InstallAHDeck,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        import_ah_note_type: ImportAHNoteType,
        add_anki_note: AddAnkiNote,
        import_ah_note: ImportAHNote,
    ):
        anki_session = anki_session_with_addon_data
        bulk_suggestions_method_mock = mocker.patch.object(AnkiHubClient, "create_suggestions_in_bulk")
        with anki_session.profile_loaded():
            ah_did = install_ah_deck()

            # Add multiple notes for new note suggestions
            note_type = import_ah_note_type(ah_did=ah_did)
            new_notes = [add_anki_note(note_type=note_type) for _ in range(3)]

            ah_nids = [next_deterministic_uuid() for _ in range(3)]
            mocker.patch("uuid.uuid4", side_effect=ah_nids)

            # Add multiple notes for change note suggestions
            ah_notes = [import_ah_note(ah_did=ah_did) for _ in range(3)]
            changed_notes = [aqt.mw.col.get_note(NoteId(ah_note.anki_nid)) for ah_note in ah_notes]
            for note in changed_notes:
                note["Front"] = "new front"
                note.flush()

            notes = new_notes + changed_notes
            note_diffs = compute_note_diffs(notes)

            result = suggest_notes_in_bulk(
                ankihub_did=ah_did,
                notes=notes,
                auto_accept=False,
                change_type=SuggestionType.NEW_CONTENT,
                comment="test",
                media_upload_cb=mocker.stub(),
                filters=bulk_filters_from_diffs(notes, note_diffs),
                note_diffs=note_diffs,
            )

            assert bulk_suggestions_method_mock.call_count == 1

            def get_ah_nids_from_suggestions(
                suggestions: List[Union[ChangeNoteSuggestion, NewNoteSuggestion]],
            ) -> List[uuid.UUID]:
                return [suggestion.ah_nid for suggestion in suggestions]

            kwargs = bulk_suggestions_method_mock.call_args.kwargs

            assert len(kwargs["new_note_suggestions"]) == 3
            assert get_ah_nids_from_suggestions(kwargs["new_note_suggestions"]) == ah_nids

            assert len(kwargs["change_note_suggestions"]) == 3
            assert get_ah_nids_from_suggestions(kwargs["change_note_suggestions"]) == [
                ah_note.ah_nid for ah_note in ah_notes
            ]

            assert not kwargs["auto_accept"]
            assert result == BulkNoteSuggestionsResult(
                new_note_suggestions_count=3,
                change_note_suggestions_count=3,
                errors_by_nid={},
            )


class TestAdjustNoteTypes:
    @pytest.mark.parametrize(
        "local_field_names, remote_field_names, expected_field_names",
        [
            # No changes
            (
                ["Text", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", ANKIHUB_NOTE_TYPE_FIELD_NAME],
            ),
            # Remote note type has an extra field
            (
                ["Text", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", "Extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", "Extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
            ),
            # Local note type has an extra field
            (
                ["Text", "Extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", "Extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
            ),
            # Remote note type has an extra field, and local note type has an extra field
            (
                ["Text", "Lecture Notes", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", "Extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", "Extra", "Lecture Notes", ANKIHUB_NOTE_TYPE_FIELD_NAME],
            ),
            # The order of the fields differs
            (
                [ANKIHUB_NOTE_TYPE_FIELD_NAME, "Extra", "Text"],
                ["Text", "Extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", "Extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
            ),
            # Same as previous, with field names in different case
            (
                [ANKIHUB_NOTE_TYPE_FIELD_NAME, "extra", "text"],
                ["Text", "Extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", "Extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
            ),
            # Same as previous, with field names in yet different case
            (
                [ANKIHUB_NOTE_TYPE_FIELD_NAME, "EXTRA", "TEXT"],
                ["text", "extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["text", "extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
            ),
            # The order of the fields differs, and local note type has an extra field
            (
                [ANKIHUB_NOTE_TYPE_FIELD_NAME, "Extra", "Text"],
                ["Text", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", "Extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
            ),
            # Local field is after ankihub_id field
            (
                ["Text", ANKIHUB_NOTE_TYPE_FIELD_NAME, "Extra"],
                ["Text", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", "Extra", ANKIHUB_NOTE_TYPE_FIELD_NAME],
            ),
            # Local-only field positioned before remote field (no adjustment needed)
            (
                ["Extra", "Text", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Text", ANKIHUB_NOTE_TYPE_FIELD_NAME],
                ["Extra", "Text", ANKIHUB_NOTE_TYPE_FIELD_NAME],
            ),
        ],
    )
    def test_align_local_fields_with_remote(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note_type: ImportAHNoteType,
        local_field_names: List[str],
        remote_field_names: List[str],
        expected_field_names: List[str],
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Create the note type with local field structure
            local_note_type = note_type_with_field_names(local_field_names)
            local_note_type = import_ah_note_type(local_note_type, force_new=True)
            mid = local_note_type["id"]

            # Create a note with field values that match the field names for easy verification
            note = aqt.mw.col.new_note(local_note_type)
            for field_name in local_field_names:
                note[field_name] = field_name
            aqt.mw.col.add_note(note, DeckId(1))

            # Prepare remote note type for import
            remote_note_type = note_type_with_field_names(remote_field_names)
            remote_note_type["id"] = mid
            importer = AnkiHubImporter()
            importer._raise_if_full_sync_required = False
            remote_note_types = {
                mid: remote_note_type,
            }

            # Perform the note type adjustment
            importer._adjust_note_types_in_anki_db(remote_note_types=remote_note_types)

            # Verify field structure was updated correctly
            updated_note_type = aqt.mw.col.models.get(mid)
            assert [field["name"] for field in updated_note_type["flds"]] == expected_field_names

            # Reload the note to check field content preservation
            updated_note = aqt.mw.col.get_note(note.id)

            expected_fields = self._build_expected_fields(local_field_names, expected_field_names, remote_note_type)
            assert dict(updated_note.items()) == expected_fields, "Field contents were not preserved correctly"

    def _build_expected_fields(
        self,
        local_field_names: List[str],
        expected_field_names: List[str],
        remote_note_type: NotetypeDict,
    ) -> Dict[str, str]:
        def with_casing_from_remote_note_type(field_name: str) -> str:
            # The field name is normalized to match the field name in the remote note type,
            # if it exists.
            remote_note_type_field_names = [field["name"] for field in remote_note_type["flds"]]
            return next(
                (name for name in remote_note_type_field_names if field_name.lower() == name.lower()),
                field_name,
            )

        result = {}
        for field_name in local_field_names:
            result[with_casing_from_remote_note_type(field_name)] = field_name
        added_field_names = [
            name
            for name in expected_field_names
            if with_casing_from_remote_note_type(name)
            not in [with_casing_from_remote_note_type(name) for name in local_field_names]
        ]
        for field_name in added_field_names:
            result[with_casing_from_remote_note_type(field_name)] = ""

        return result

    @pytest.mark.parametrize("raise_if_full_sync_required", [True, False])
    def test_adjusts_multiple_note_types(
        self,
        anki_session_with_addon_data: AnkiSession,
        raise_if_full_sync_required: bool,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            # for testing creating missing note type
            ankihub_basic_1 = copy.deepcopy(aqt.mw.col.models.by_name("Basic"))
            ankihub_basic_1["id"] = 1
            ankihub_basic_1["name"] = "AnkiHub Basic 1"
            ankihub_basic_1 = modified_note_type(ankihub_basic_1)

            # for testing updating existing note type
            ankihub_basic_2 = copy.deepcopy(aqt.mw.col.models.by_name("Basic"))
            ankihub_basic_2["name"] = "AnkiHub Basic 2"
            ankihub_basic_2 = modified_note_type(ankihub_basic_2)
            # ... save the note type
            ankihub_basic_2["id"] = 0
            changes = aqt.mw.col.models.add_dict(ankihub_basic_2)
            ankihub_basic_2["id"] = changes.id
            # ... then add a field
            new_field = aqt.mw.col.models.new_field("foo")
            new_field["ord"] = 2
            aqt.mw.col.models.add_field(ankihub_basic_2, new_field)
            # ... and change the name
            ankihub_basic_2["name"] = "AnkiHub Basic 2 (new)"

            remote_note_types = {
                ankihub_basic_1["id"]: ankihub_basic_1,
                ankihub_basic_2["id"]: ankihub_basic_2,
            }
            importer = AnkiHubImporter()
            importer._raise_if_full_sync_required = raise_if_full_sync_required

            if raise_if_full_sync_required:
                with pytest.raises(ChangesRequireFullSyncError):
                    importer._adjust_note_types_in_anki_db(remote_note_types)
            else:
                importer._adjust_note_types_in_anki_db(remote_note_types)

                assert aqt.mw.col.models.by_name("AnkiHub Basic 1") is not None
                assert aqt.mw.col.models.get(ankihub_basic_2["id"])["flds"][3]["name"] == "foo"
                assert aqt.mw.col.models.get(ankihub_basic_2["id"])["name"] == "AnkiHub Basic 2 (new)"


def test_reset_note_types_of_notes(anki_session_with_addon_data: AnkiSession):
    anki_session = anki_session_with_addon_data
    with anki_session.profile_loaded():
        mw = anki_session.mw

        # create a note and save it
        basic = mw.col.models.by_name("Basic")
        note = mw.col.new_note(basic)
        note["Front"] = "abc"
        note["Back"] = "abc"
        mw.col.add_note(note, mw.col.decks.active()[0])

        cloze = mw.col.models.by_name("Cloze")

        # change the note type of the note using reset_note_types_of_notes
        nid_mid_pairs = [
            (NoteId(note.id), NotetypeId(cloze["id"])),
        ]
        change_note_types_of_notes(nid_mid_pairs)

        assert mw.col.get_note(note.id).mid == cloze["id"]


class TestAnkiHubImporter:
    def test_import_new_deck(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            mw = anki_session.mw

            # import the apkg to get the note types, then delete the deck
            file = str(ANKIHUB_SAMPLE_DECK_APKG.absolute())
            importer = AnkiPackageImporter(mw.col, file)
            importer.run()
            mw.col.decks.remove([mw.col.decks.id_for_name("Testdeck")])

            ah_did = next_deterministic_uuid()
            dids_before_import = all_dids()
            ankihub_importer = AnkiHubImporter()
            import_result = ankihub_importer.import_ankihub_deck(
                ankihub_did=ah_did,
                notes=ankihub_sample_deck_notes_data(),
                deck_name="test",
                is_first_import_of_deck=True,
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                note_types=SAMPLE_NOTE_TYPES,
                protected_fields={},
                protected_tags=[],
                suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
                suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
            )
            anki_did = import_result.anki_did
            new_dids = all_dids() - dids_before_import

            assert (
                len(new_dids) == 1
            )  # we have no mechanism for importing subdecks from a csv yet, so ti will be just onen deck
            assert anki_did == list(new_dids)[0]

            assert len(import_result.created_nids) == 3
            assert len(import_result.updated_nids) == 0

            assert_that_only_ankihub_sample_deck_info_in_database(ah_did=ah_did)

    def test_import_existing_deck_1(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            mw = anki_session.mw

            # import the apkg
            file = str(ANKIHUB_SAMPLE_DECK_APKG.absolute())
            importer = AnkiPackageImporter(mw.col, file)
            importer.run()
            existing_did = mw.col.decks.id_for_name("Testdeck")

            ah_did = next_deterministic_uuid()
            dids_before_import = all_dids()
            ankihub_importer = AnkiHubImporter()
            import_result = ankihub_importer.import_ankihub_deck(
                ankihub_did=ah_did,
                notes=ankihub_sample_deck_notes_data(),
                deck_name="test",
                is_first_import_of_deck=True,
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                note_types=SAMPLE_NOTE_TYPES,
                protected_fields={},
                protected_tags=[],
                suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
                suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
            )
            anki_did = import_result.anki_did
            new_dids = all_dids() - dids_before_import

            assert not new_dids
            assert anki_did == existing_did

            # no notes should be changed because they already exist
            assert len(import_result.created_nids) == 0
            assert len(import_result.updated_nids) == 0

            assert_that_only_ankihub_sample_deck_info_in_database(ah_did=ah_did)

    def test_import_existing_deck_2(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            mw = anki_session.mw

            # import the apkg
            file = str(ANKIHUB_SAMPLE_DECK_APKG.absolute())
            importer = AnkiPackageImporter(mw.col, file)
            importer.run()

            # move one card to another deck
            other_deck_id = mw.col.decks.add_normal_deck_with_name("other deck").id
            cids = mw.col.find_cards("deck:Testdeck")
            assert len(cids) == 3
            mw.col.set_deck([cids[0]], other_deck_id)

            ah_did = next_deterministic_uuid()
            dids_before_import = all_dids()
            ankihub_importer = AnkiHubImporter()
            import_result = ankihub_importer.import_ankihub_deck(
                ankihub_did=ah_did,
                notes=ankihub_sample_deck_notes_data(),
                deck_name="test",
                is_first_import_of_deck=False,
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                note_types=SAMPLE_NOTE_TYPES,
                protected_fields={},
                protected_tags=[],
                suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
                suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
            )
            anki_did = import_result.anki_did
            new_dids = all_dids() - dids_before_import

            # when the existing cards are in multiple seperate decks a new deck is created
            assert len(new_dids) == 1
            assert anki_did == list(new_dids)[0]

            # no notes should be changed because they already exist
            assert len(import_result.created_nids) == 0
            assert len(import_result.updated_nids) == 0

            assert_that_only_ankihub_sample_deck_info_in_database(ah_did=ah_did)

    def test_import_existing_deck_3(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            mw = anki_session.mw

            # import the apkg
            file = str(ANKIHUB_SAMPLE_DECK_APKG.absolute())
            importer = AnkiPackageImporter(mw.col, file)
            importer.run()
            existing_did = mw.col.decks.id_for_name("Testdeck")

            # modify two notes
            note_1 = mw.col.get_note(NoteId(1608240057545))
            note_1["Front"] = "new front"

            note_2 = mw.col.get_note(NoteId(1656968819662))
            note_2.tags.append("foo")

            mw.col.update_notes([note_1, note_2])

            # delete one note
            mw.col.remove_notes([NoteId(1608240029527)])

            ah_did = next_deterministic_uuid()
            dids_before_import = all_dids()
            ankihub_importer = AnkiHubImporter()
            import_result = ankihub_importer.import_ankihub_deck(
                ankihub_did=ah_did,
                notes=ankihub_sample_deck_notes_data(),
                deck_name="test",
                is_first_import_of_deck=True,
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                note_types=SAMPLE_NOTE_TYPES,
                protected_fields={},
                protected_tags=[],
                suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
                suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
            )
            anki_did = import_result.anki_did
            new_dids = all_dids() - dids_before_import

            assert not new_dids
            assert anki_did == existing_did

            assert len(import_result.created_nids) == 1
            assert len(import_result.updated_nids) == 2

            assert_that_only_ankihub_sample_deck_info_in_database(ah_did=ah_did)

    def test_import_anking_deck_with_previous_version(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        mocker: MockerFixture,
        add_anki_note: AddAnkiNote,
        ankihub_basic_note_type: NotetypeDict,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Mock the threshold to 1 for easier testing
            mocker.patch("ankihub.main.importing.MIN_ANKING_CARDS_FOR_PREVIOUS_DECK", 1)

            # Create an existing AnKing deck
            existing_anking_did = aqt.mw.col.decks.add_normal_deck_with_name("AnKing Overhaul").id

            # Create a note that will be part of the AnKing deck
            ah_did = config.anking_deck_id  # Use the actual AnKing deck ID
            note_info = NoteInfoFactory.create(ah_nid=next_deterministic_uuid(), mid=ankihub_basic_note_type["id"])

            # Add the note to the existing Anki deck
            note = add_anki_note(
                anki_nid=NoteId(note_info.anki_nid),
                anki_did=DeckId(existing_anking_did),
                note_type=ankihub_basic_note_type,
            )

            dids_before_import = all_dids()

            # Import the AnKing deck
            import_result = self._import_notes(
                ah_did=ah_did,
                ah_notes=[note_info],
                note_types={note.mid: aqt.mw.col.models.get(note.mid)},
                is_first_import_of_deck=True,
            )

            new_dids = all_dids() - dids_before_import

            # There should be no new decks created
            assert len(new_dids) == 0
            assert import_result.anki_did == existing_anking_did

            # Verify the card is still in the existing deck
            assert note.cards()[0].did == existing_anking_did

    def test_import_anking_deck_with_multiple_candidate_decks(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        mocker: MockerFixture,
        add_anki_note: AddAnkiNote,
        ankihub_basic_note_type: NotetypeDict,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Mock the threshold to 1 for easier testing
            mocker.patch("ankihub.main.importing.MIN_ANKING_CARDS_FOR_PREVIOUS_DECK", 1)

            # Create multiple decks with "anking" in the name
            anking_deck1_did = aqt.mw.col.decks.add_normal_deck_with_name("AnKing v11").id
            anking_deck2_did = aqt.mw.col.decks.add_normal_deck_with_name("AnKing v12").id

            ah_did = config.anking_deck_id

            # Create notes for both decks
            note_info1 = NoteInfoFactory.create(ah_nid=next_deterministic_uuid(), mid=ankihub_basic_note_type["id"])
            note_info2 = NoteInfoFactory.create(ah_nid=next_deterministic_uuid(), mid=ankihub_basic_note_type["id"])

            # Add notes to different AnKing decks
            note1 = add_anki_note(
                anki_nid=NoteId(note_info1.anki_nid),
                anki_did=DeckId(anking_deck1_did),
                note_type=ankihub_basic_note_type,
            )
            note2 = add_anki_note(
                anki_nid=NoteId(note_info2.anki_nid),
                anki_did=DeckId(anking_deck2_did),
                note_type=ankihub_basic_note_type,
            )

            dids_before_import = all_dids()

            # Import the AnKing deck
            import_result = self._import_notes(
                ah_did=ah_did,
                ah_notes=[note_info1, note_info2],
                note_types={note1.mid: aqt.mw.col.models.get(note1.mid)},
                is_first_import_of_deck=True,
            )

            new_dids = all_dids() - dids_before_import

            # Should create a new deck since multiple candidates exist
            assert len(new_dids) == 1
            assert import_result.anki_did in new_dids
            assert import_result.anki_did not in [anking_deck1_did, anking_deck2_did]

            # Cards should remain in their respective decks
            assert note1.cards()[0].did == anking_deck1_did
            assert note2.cards()[0].did == anking_deck2_did

    def test_import_anking_deck_with_nested_anking_decks(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        mocker: MockerFixture,
        add_anki_note: AddAnkiNote,
        ankihub_basic_note_type: NotetypeDict,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Mock the threshold to 1 for easier testing
            mocker.patch("ankihub.main.importing.MIN_ANKING_CARDS_FOR_PREVIOUS_DECK", 1)

            # Create nested AnKing decks
            parent_deck_did = aqt.mw.col.decks.add_normal_deck_with_name("AnKing Parent").id
            child_deck_did = aqt.mw.col.decks.add_normal_deck_with_name("AnKing Parent::AnKing Child").id

            ah_did = config.anking_deck_id

            # Create a note in the child deck
            note_info = NoteInfoFactory.create(ah_nid=next_deterministic_uuid(), mid=ankihub_basic_note_type["id"])

            # Add the note to the child deck
            note = add_anki_note(
                anki_nid=NoteId(note_info.anki_nid),
                anki_did=DeckId(child_deck_did),
                note_type=ankihub_basic_note_type,
            )

            dids_before_import = all_dids()

            # Import the AnKing deck
            import_result = self._import_notes(
                ah_did=ah_did,
                ah_notes=[note_info],
                note_types={note.mid: aqt.mw.col.models.get(note.mid)},
                is_first_import_of_deck=True,
            )

            new_dids = all_dids() - dids_before_import

            # Should use the parent deck (not the child) due to exclude_descendant_decks
            assert len(new_dids) == 0
            assert import_result.anki_did == parent_deck_did

            # Card should remain in the child deck
            assert note.cards()[0].did == child_deck_did

    @pytest.mark.parametrize(
        "num_cards, threshold, should_reuse_deck",
        [
            (5, 10, False),  # Below threshold - create new deck
            (10, 10, True),  # Meets threshold - reuse existing deck
        ],
    )
    def test_import_anking_deck_threshold_behavior(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        mocker: MockerFixture,
        add_anki_note: AddAnkiNote,
        ankihub_basic_note_type: NotetypeDict,
        num_cards: int,
        threshold: int,
        should_reuse_deck: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Mock the threshold
            mocker.patch("ankihub.main.importing.MIN_ANKING_CARDS_FOR_PREVIOUS_DECK", threshold)

            # Create an existing AnKing deck
            existing_anking_did = aqt.mw.col.decks.add_normal_deck_with_name("AnKing Overhaul").id

            ah_did = config.anking_deck_id

            # Create the specified number of notes in the existing deck
            note_infos = []
            for i in range(num_cards):
                note_info = NoteInfoFactory.create(ah_nid=next_deterministic_uuid(), mid=ankihub_basic_note_type["id"])
                note_infos.append(note_info)

                # Add the note to the existing Anki deck
                add_anki_note(
                    anki_nid=NoteId(note_info.anki_nid),
                    anki_did=DeckId(existing_anking_did),
                    note_type=ankihub_basic_note_type,
                )

            dids_before_import = all_dids()

            # Import the AnKing deck
            import_result = self._import_notes(
                ah_did=ah_did,
                ah_notes=note_infos,
                note_types={ankihub_basic_note_type["id"]: ankihub_basic_note_type},
                is_first_import_of_deck=True,
            )

            new_dids = all_dids() - dids_before_import

            if should_reuse_deck:
                # Should reuse the existing deck
                assert len(new_dids) == 0
                assert import_result.anki_did == existing_anking_did
            else:
                # Should create a new deck
                assert len(new_dids) == 1
                assert import_result.anki_did in new_dids
                assert import_result.anki_did != existing_anking_did

    def test_update_deck(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            anki_did, ah_did = install_sample_ah_deck()
            first_local_did = anki_did

            dids_before_import = all_dids()
            ankihub_importer = AnkiHubImporter()
            import_result = ankihub_importer.import_ankihub_deck(
                ankihub_did=ah_did,
                notes=ankihub_sample_deck_notes_data(),
                note_types=SAMPLE_NOTE_TYPES,
                deck_name="test",
                is_first_import_of_deck=False,
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                protected_fields={},
                protected_tags=[],
                anki_did=first_local_did,
                suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
                suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
            )
            second_anki_did = import_result.anki_did
            new_dids = all_dids() - dids_before_import

            assert len(new_dids) == 0
            assert first_local_did == second_anki_did

            # no notes should be changed because they already exist
            assert len(import_result.created_nids) == 0
            assert len(import_result.updated_nids) == 0

            assert_that_only_ankihub_sample_deck_info_in_database(ah_did=ah_did)

    def test_update_deck_when_it_was_deleted(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            mw = anki_session.mw

            anki_did, ah_did = install_sample_ah_deck()
            first_local_did = anki_did

            # move cards to another deck and remove the original one
            other_deck = mw.col.decks.add_normal_deck_with_name("other deck").id
            cids = mw.col.find_cards(f"deck:{mw.col.decks.name(first_local_did)}")
            assert len(cids) == 3
            mw.col.set_deck(cids, other_deck)
            mw.col.decks.remove([first_local_did])

            dids_before_import = all_dids()
            ankihub_importer = AnkiHubImporter()
            import_result = ankihub_importer.import_ankihub_deck(
                ankihub_did=ah_did,
                notes=ankihub_sample_deck_notes_data(),
                note_types=SAMPLE_NOTE_TYPES,
                deck_name="test",
                is_first_import_of_deck=False,
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                protected_fields={},
                protected_tags=[],
                anki_did=first_local_did,
                suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
                suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
            )
            second_anki_did = import_result.anki_did
            new_dids = all_dids() - dids_before_import

            # deck with first_local_did should be recreated
            assert len(new_dids) == 1
            assert list(new_dids)[0] == first_local_did
            assert second_anki_did == first_local_did

            # no notes should be changed because they already exist
            assert len(import_result.created_nids) == 0
            assert len(import_result.updated_nids) == 0

            assert_that_only_ankihub_sample_deck_info_in_database(ah_did=ah_did)

    @pytest.mark.parametrize(
        """note_type_name,
        is_anking_notes_types_addon_installed,
        is_projekt_anki_addon_installed,
        expected_template_and_css_updated""",
        [
            # Note types without anking or projektanki in the name are always updated
            ("Basic", True, True, True),
            # Note types with anking in the name are not updated if the AnKing note types addon is installed
            ("AnKing Basic", False, False, True),
            ("AnKing Basic", True, False, False),
            # Note types with projektanki in the name are not updated if the ProjektAnki note types addon is installed
            ("ProjektAnki Basic", False, False, True),
            ("ProjektAnki Basic", False, True, False),
        ],
    )
    def test_note_type_templates_and_css_are_updated(
        self,
        anki_session_with_addon_data: AnkiSession,
        ankihub_basic_note_type: NotetypeDict,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        import_ah_note_type: ImportAHNoteType,
        mocker: MockerFixture,
        note_type_name: str,
        is_anking_notes_types_addon_installed: bool,
        is_projekt_anki_addon_installed: bool,
        expected_template_and_css_updated: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = next_deterministic_uuid()

            # Set up the note type
            ankihub_basic_note_type["name"] = note_type_name
            ankihub_basic_note_type["tmpls"][0]["qfmt"] = "{{Front}}"
            ankihub_basic_note_type["tmpls"][0]["qfmt"] = "{{Back}}"
            old_css = "old css"
            ankihub_basic_note_type["css"] = old_css
            import_ah_note_type(ah_did=ah_did, note_type=ankihub_basic_note_type)

            # Import the note type again with updated templates
            new_note_type = copy.deepcopy(ankihub_basic_note_type)

            new_qfmt = "{{Front}} text added to qfmt"
            new_note_type["tmpls"][0]["qfmt"] = new_qfmt

            new_afmt = "{{Back}} text added to afmt"
            new_note_type["tmpls"][0]["afmt"] = new_afmt

            new_css = "new css"
            new_note_type["css"] = new_css

            if is_anking_notes_types_addon_installed:
                mocker.patch(
                    "ankihub.main.importing.is_anking_note_types_addon_installed",
                    return_value=True,
                )

            if is_projekt_anki_addon_installed:
                mocker.patch(
                    "ankihub.main.importing.is_projektanki_note_types_addon_installed",
                    return_value=True,
                )

            import_result = self._import_notes(
                ah_notes=[],
                note_types={new_note_type["id"]: new_note_type},
                ah_did=ah_did,
                is_first_import_of_deck=False,
            )

            # Check that the note type templates were updated if the AnKing note types addon is not installed
            updated_note_type = aqt.mw.col.models.get(ankihub_basic_note_type["id"])

            updated_qfmt = updated_note_type["tmpls"][0]["qfmt"]
            if expected_template_and_css_updated:
                assert new_qfmt in updated_qfmt
            else:
                assert new_qfmt not in updated_qfmt
            assert ANKIHUB_HTML_END_COMMENT in updated_qfmt
            assert ANKIHUB_SNIPPET_MARKER in updated_qfmt

            updated_afmt = updated_note_type["tmpls"][0]["afmt"]
            if expected_template_and_css_updated:
                assert new_afmt in updated_afmt
                assert new_css in updated_note_type["css"]
            else:
                assert new_afmt not in updated_afmt
                assert new_css not in updated_note_type["css"]
            assert ANKIHUB_HTML_END_COMMENT in updated_afmt
            assert ANKIHUB_SNIPPET_MARKER in updated_afmt

            # Check that there were no unwanted changes
            assert len(import_result.created_nids) == 0
            assert len(import_result.updated_nids) == 0
            assert len(import_result.marked_as_deleted_nids) == 0
            assert len(import_result.deleted_nids) == 0

    def test_update_deck_with_subdecks(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            mw = anki_session.mw

            anki_did, ah_did = install_sample_ah_deck()

            # add a subdeck tag to a note
            notes_data = ankihub_sample_deck_notes_data()
            note_data = notes_data[0]
            note_data.tags = [f"{SUBDECK_TAG}::Testdeck::A::B"]
            note = mw.col.get_note(NoteId(note_data.anki_nid))

            # import the deck again, now with the changed note data
            dids_before_import = all_dids()
            ankihub_importer = AnkiHubImporter()
            import_result = ankihub_importer.import_ankihub_deck(
                ankihub_did=ah_did,
                notes=notes_data,
                deck_name="test",
                is_first_import_of_deck=False,
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                note_types=SAMPLE_NOTE_TYPES,
                protected_fields={},
                protected_tags=[],
                anki_did=anki_did,
                subdecks=True,
                suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
                suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
            )
            second_anki_did = import_result.anki_did
            new_dids = all_dids() - dids_before_import

            # assert that two new decks were created
            assert len(new_dids) == 2
            assert anki_did == second_anki_did
            assert mw.col.decks.by_name("Testdeck::A::B") is not None

            # one note should be updated
            assert len(import_result.created_nids) == 0
            assert len(import_result.updated_nids) == 1

            assert_that_only_ankihub_sample_deck_info_in_database(ah_did=ah_did)

            # check that cards of the note were moved to the subdeck
            assert note.cards()
            for card in note.cards():
                assert card.did == mw.col.decks.id_for_name("Testdeck::A::B")

    def _import_updated_note(
        self,
        ah_did: uuid.UUID,
        note_data: NoteInfo,
        protected_fields: Dict[int, List[str]],
    ) -> AnkiHubImporter:
        """Imports note_data as an update to an existing note and returns the importer."""
        importer = AnkiHubImporter()
        importer.import_ankihub_deck(
            ankihub_did=ah_did,
            notes=[note_data],
            deck_name="test",
            is_first_import_of_deck=False,
            behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
            note_types={NotetypeId(note_data.mid): ankihub_db.note_type_dict(NotetypeId(note_data.mid))},
            protected_fields=protected_fields,
            protected_tags=[],
            suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
            suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
        )
        return importer

    def test_overwritten_local_content_is_tracked(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
    ):
        """The tallies behind the overwrite summary log make reports of personal content
        disappearing after a sync diagnosable from an uploaded log file."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_data = import_ah_note(ah_did=ah_did)

            note = aqt.mw.col.get_note(ankihub_db.anki_nid_for_ankihub_nid(note_data.ah_nid))
            note["Back"] = "personal content"
            note.tags = ["Semester-1::Week-1"]
            aqt.mw.col.update_note(note)

            # The remote version changes Front, has nothing in Back and lacks the personal tag.
            note_data.fields = [
                Field(name="Front", value="remote front"),
                Field(name="Back", value=""),
            ]
            note_data.tags = []

            importer = self._import_updated_note(ah_did, note_data, protected_fields={})

            assert importer._overwritten_fields.counts == {"Front": 1, "Back": 1}
            assert importer._overwritten_fields.sample_nids["Back"] == [note.id]
            # Only Back had its content emptied; Front was replaced by other content.
            assert importer._cleared_fields.counts == {"Back": 1}
            assert importer._removed_tags.counts == {"Semester-1::Week-1": 1}
            assert not importer._protect_tags_on_overwritten_notes

    def test_protect_tags_of_notes_with_overwritten_content_are_tracked(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
    ):
        """A protect tag that doesn't match a field of the note (e.g. a typo) doesn't protect
        anything, so it is reported together with the content it failed to protect."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_data = import_ah_note(ah_did=ah_did)

            note = aqt.mw.col.get_note(ankihub_db.anki_nid_for_ankihub_nid(note_data.ah_nid))
            note["Front"] = "personal front"
            note["Back"] = "personal back"
            note.tags = ["AnkiHub_Protect::Bakc", "other_tag"]
            aqt.mw.col.update_note(note)

            note_data.fields = [
                Field(name="Front", value="remote front"),
                Field(name="Back", value="remote back"),
            ]
            note_data.tags = []

            importer = self._import_updated_note(ah_did, note_data, protected_fields={})

            assert importer._overwritten_fields.counts == {"Front": 1, "Back": 1}
            assert importer._protect_tags_on_overwritten_notes.counts == {"AnkiHub_Protect::Bakc": 1}
            assert importer._protect_tags_on_overwritten_notes.sample_nids == {"AnkiHub_Protect::Bakc": [note.id]}

    def test_protected_field_content_is_not_overwritten_or_tracked(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_data = import_ah_note(ah_did=ah_did)

            note = aqt.mw.col.get_note(ankihub_db.anki_nid_for_ankihub_nid(note_data.ah_nid))
            note["Back"] = "personal content"
            aqt.mw.col.update_note(note)

            note_data.fields = [
                Field(name="Front", value="remote front"),
                Field(name="Back", value=""),
            ]

            importer = self._import_updated_note(ah_did, note_data, protected_fields={note.mid: ["Back"]})

            assert aqt.mw.col.get_note(note.id)["Back"] == "personal content"
            assert "Back" not in importer._overwritten_fields.counts
            assert note.mid not in importer._overwritten_mids_without_protection

    def test_import_deck_and_check_that_values_are_saved_to_databases(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            # import the deck to setup note types
            _, ah_did = install_sample_ah_deck()

            note_data = ankihub_sample_deck_notes_data()[0]

            # set fields and tags of note_data
            # so that we can check if protected fields and tags are handled correctly
            protected_field_name = note_data.fields[0].name
            note_data.fields[0].value = "new field content"
            note_type_id = note_data.mid

            note_data.tags = ["tag1", "tag2"]

            nid = NoteId(note_data.anki_nid)
            note = mw.col.get_note(nid)
            note.tags = ["protected_tag"]

            protected_field_content = "protected field content"
            note[protected_field_name] = protected_field_content

            note.flush()

            importer = AnkiHubImporter()
            importer.import_ankihub_deck(
                ankihub_did=ah_did,
                notes=[note_data],
                deck_name="test",
                is_first_import_of_deck=False,
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                protected_fields={note_type_id: [protected_field_name]},
                protected_tags=["protected_tag"],
                note_types=SAMPLE_NOTE_TYPES,
                suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
                suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
            )

            # assert that the fields are saved correctly in the Anki DB (protected)
            assert note[protected_field_name] == protected_field_content

            # assert that the tags are saved correctly in the Anki DB (protected)
            note = mw.col.get_note(nid)
            assert set(note.tags) == set(["tag1", "tag2", "protected_tag"])

            # assert that the note_data was saved correctly in the AnkiHub DB (without modifications)
            note_data_from_db = ankihub_db.note_data(nid)
            assert note_data_from_db == note_data

    @pytest.mark.parametrize(
        # Deleted notes are not considered as conflicting notes and can be overwritten.
        "first_note_is_soft_deleted",
        [True, False],
    )
    def test_conflicting_notes_dont_get_imported(
        self,
        anki_session_with_addon_data: AnkiSession,
        ankihub_basic_note_type: NotetypeDict,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        first_note_is_soft_deleted: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            anki_nid = NoteId(1)
            mid_1 = ankihub_basic_note_type["id"]
            note_type_2 = create_copy_of_note_type(mw, ankihub_basic_note_type)
            mid_2 = note_type_2["id"]

            # Import the first note
            ah_did_1 = next_deterministic_uuid()
            note_info_1 = NoteInfoFactory.create(
                anki_nid=anki_nid,
                tags=["tag1"],
                mid=mid_1,
                last_update_type=(SuggestionType.DELETE if first_note_is_soft_deleted else None),
            )
            import_result = self._import_notes(
                [note_info_1],
                is_first_import_of_deck=True,
                ah_did=ah_did_1,
                note_types={mid_1: ankihub_basic_note_type},
            )

            mod_before = AnkiHubNote.get(AnkiHubNote.anki_note_id == anki_nid).mod
            sleep(1)  # Sleep to test for mod value changes

            # Import a second note with the same anki_nid
            ah_did_2 = next_deterministic_uuid()
            note_info_2 = NoteInfoFactory.create(
                anki_nid=anki_nid,
                tags=["tag2"],
                mid=mid_2,
            )
            import_result = self._import_notes(
                [note_info_2],
                is_first_import_of_deck=True,
                ah_did=ah_did_2,
                note_types={mid_2: note_type_2},
            )

            if first_note_is_soft_deleted:
                assert import_result.created_nids == [anki_nid]
                assert import_result.updated_nids == []
                assert import_result.skipped_nids == []
                assert import_result.deleted_nids == []
            else:
                assert import_result.created_nids == []
                assert import_result.updated_nids == []
                assert import_result.skipped_nids == [anki_nid]
                assert import_result.deleted_nids == []

            if first_note_is_soft_deleted:
                expected_ah_note = note_info_2
            else:
                expected_ah_note = note_info_1

            # Check the note data in the AnkiHub DB
            assert ankihub_db.note_data(anki_nid) == expected_ah_note

            # Check the mod value in the AnkiHub DB
            mod_after = AnkiHubNote.get(AnkiHubNote.anki_note_id == anki_nid).mod
            if first_note_is_soft_deleted:
                assert mod_after > mod_before
            else:
                assert mod_after == mod_before

            # Check the note data in the Anki DB
            assert to_note_data(mw.col.get_note(anki_nid)) == expected_ah_note

    @pytest.mark.parametrize(
        "behavior_on_remote_note_deleted, note_has_review",
        [
            (BehaviorOnRemoteNoteDeleted.NEVER_DELETE, False),
            (BehaviorOnRemoteNoteDeleted.NEVER_DELETE, True),
            (BehaviorOnRemoteNoteDeleted.DELETE_IF_NO_REVIEWS, False),
            (BehaviorOnRemoteNoteDeleted.DELETE_IF_NO_REVIEWS, True),
        ],
    )
    def test_import_note_deletion(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note: ImportAHNote,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        next_deterministic_id: Callable[[], int],
        behavior_on_remote_note_deleted: BehaviorOnRemoteNoteDeleted,
        note_has_review: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = next_deterministic_uuid()
            anki_did = DeckId(next_deterministic_id())
            ah_note = import_ah_note(ah_did=ah_did, anki_did=anki_did)

            if note_has_review:
                record_review_for_anki_nid(NoteId(ah_note.anki_nid))

            ah_note.last_update_type = SuggestionType.DELETE

            dids_before_import = all_dids()

            import_result = self._import_notes(
                [ah_note],
                behavior_on_remote_note_deleted=behavior_on_remote_note_deleted,
                is_first_import_of_deck=False,
                ah_did=ah_did,
                anki_did=anki_did,
            )

            new_dids = all_dids() - dids_before_import

            assert not new_dids

            if behavior_on_remote_note_deleted == BehaviorOnRemoteNoteDeleted.NEVER_DELETE or (
                behavior_on_remote_note_deleted == BehaviorOnRemoteNoteDeleted.DELETE_IF_NO_REVIEWS and note_has_review
            ):
                anki_note = aqt.mw.col.get_note(NoteId(ah_note.anki_nid))
                assert TAG_FOR_DELETED_NOTES in anki_note.tags
                assert anki_note[ANKIHUB_NOTE_TYPE_FIELD_NAME] == ""

                assert len(import_result.created_nids) == 0
                assert len(import_result.updated_nids) == 0
                assert len(import_result.marked_as_deleted_nids) == 1
                assert len(import_result.deleted_nids) == 0
            elif behavior_on_remote_note_deleted == BehaviorOnRemoteNoteDeleted.DELETE_IF_NO_REVIEWS:
                with pytest.raises(NotFoundError):
                    aqt.mw.col.get_note(NoteId(ah_note.anki_nid))

                assert len(import_result.created_nids) == 0
                assert len(import_result.updated_nids) == 0
                assert len(import_result.marked_as_deleted_nids) == 0
                assert len(import_result.deleted_nids) == 1

    def test_import_note_deletion_with_one_note_deleted_and_one_marked_as_deleted(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note: ImportAHNote,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        next_deterministic_id: Callable[[], int],
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = next_deterministic_uuid()
            anki_did = DeckId(next_deterministic_id())

            ah_note_1 = import_ah_note(ah_did=ah_did, anki_did=anki_did)
            ah_note_1.last_update_type = SuggestionType.DELETE
            record_review_for_anki_nid(NoteId(ah_note_1.anki_nid))

            ah_note_2 = import_ah_note(ah_did=ah_did, anki_did=anki_did)
            ah_note_2.last_update_type = SuggestionType.DELETE

            import_result = self._import_notes(
                [ah_note_1, ah_note_2],
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.DELETE_IF_NO_REVIEWS,
                is_first_import_of_deck=False,
                ah_did=ah_did,
                anki_did=anki_did,
            )

            anki_note_1 = aqt.mw.col.get_note(NoteId(ah_note_1.anki_nid))
            assert TAG_FOR_DELETED_NOTES in anki_note_1.tags
            assert anki_note_1[ANKIHUB_NOTE_TYPE_FIELD_NAME] == ""

            with pytest.raises(NotFoundError):
                aqt.mw.col.get_note(NoteId(ah_note_2.anki_nid))

            assert len(import_result.created_nids) == 0
            assert len(import_result.updated_nids) == 0
            assert len(import_result.marked_as_deleted_nids) == 1
            assert len(import_result.deleted_nids) == 1

    @pytest.mark.parametrize(
        "behavior_on_remote_note_deleted",
        [
            BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
            BehaviorOnRemoteNoteDeleted.DELETE_IF_NO_REVIEWS,
        ],
    )
    def test_import_note_deletion_for_note_that_doesnt_exist_in_anki(
        self,
        anki_session_with_addon_data: AnkiSession,
        ankihub_basic_note_type: NotetypeDict,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        next_deterministic_id: Callable[[], int],
        behavior_on_remote_note_deleted: BehaviorOnRemoteNoteDeleted,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = next_deterministic_uuid()
            anki_did = DeckId(next_deterministic_id())

            ah_note = NoteInfoFactory.create(
                last_update_type=SuggestionType.DELETE,
                mid=ankihub_basic_note_type["id"],
            )
            import_result = self._import_notes(
                [ah_note],
                note_types={ankihub_basic_note_type["id"]: ankihub_basic_note_type},
                behavior_on_remote_note_deleted=behavior_on_remote_note_deleted,
                is_first_import_of_deck=False,
                ah_did=ah_did,
                anki_did=anki_did,
            )

            with pytest.raises(NotFoundError):
                aqt.mw.col.get_note(NoteId(ah_note.anki_nid))

            assert len(import_result.created_nids) == 0
            assert len(import_result.updated_nids) == 0
            assert len(import_result.marked_as_deleted_nids) == 0
            assert len(import_result.deleted_nids) == 0

    @pytest.mark.parametrize("recommended_deck_settings", [True, False])
    def test_import_new_deck_uses_ankihub_deck_config(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        recommended_deck_settings: bool,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            mw = anki_session.mw
            file = str(ANKIHUB_SAMPLE_DECK_APKG.absolute())
            importer = AnkiPackageImporter(mw.col, file)
            importer.run()
            mw.col.decks.remove([mw.col.decks.id_for_name("Testdeck")])

            ah_did = next_deterministic_uuid()
            ankihub_importer = AnkiHubImporter()
            import_result = ankihub_importer.import_ankihub_deck(
                ankihub_did=ah_did,
                notes=ankihub_sample_deck_notes_data(),
                deck_name="test",
                is_first_import_of_deck=True,
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                note_types=SAMPLE_NOTE_TYPES,
                protected_fields={},
                protected_tags=[],
                suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
                suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
                recommended_deck_settings=recommended_deck_settings,
            )
            anki_did = import_result.anki_did
            deck_config = mw.col.decks.config_dict_for_deck_id(anki_did)
            if recommended_deck_settings:
                assert deck_config["name"] == ANKIHUB_PRESET_NAME
            else:
                assert deck_config["name"] != ANKIHUB_PRESET_NAME

    @pytest.mark.parametrize(
        "raise_if_full_sync_required",
        [True, False],
    )
    def test_import_with_field_added_to_note_type(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        next_deterministic_id: Callable[[], int],
        ankihub_basic_note_type: NotetypeDict,
        import_ah_note_type: ImportAHNoteType,
        raise_if_full_sync_required: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = next_deterministic_uuid()
            anki_did = DeckId(next_deterministic_id())

            import_ah_note_type(ankihub_basic_note_type, ah_did)

            updated_note_type = copy.deepcopy(ankihub_basic_note_type)
            new_field = aqt.mw.col.models.new_field("new_field")
            updated_note_type["flds"].append(new_field)

            def import_note_type(note_type: NotetypeDict) -> AnkiHubImportResult:
                return self._import_notes(
                    [],
                    is_first_import_of_deck=False,
                    ah_did=ah_did,
                    anki_did=anki_did,
                    note_types={note_type["id"]: note_type},
                    raise_if_full_sync_required=raise_if_full_sync_required,
                )

            if raise_if_full_sync_required:
                with pytest.raises(ChangesRequireFullSyncError) as changes_require_full_sync_error:
                    import_note_type(updated_note_type)

                assert changes_require_full_sync_error.value.affected_note_type_ids == {updated_note_type["id"]}
            else:
                import_result = import_note_type(updated_note_type)
                assert len(import_result.created_nids) == 0
                assert len(import_result.updated_nids) == 0
                assert len(import_result.deleted_nids) == 0

                note_type = aqt.mw.col.models.get(NotetypeId(updated_note_type["id"]))
                assert len(note_type["flds"]) == len(ankihub_basic_note_type["flds"]) + 1
                assert note_type["flds"][-1]["name"] == "new_field"

    @pytest.mark.parametrize(
        "raise_if_full_sync_required",
        [True, False],
    )
    def test_import_note_type_with_changed_amount_of_templates(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        next_deterministic_id: Callable[[], int],
        ankihub_basic_note_type: NotetypeDict,
        import_ah_note_type: ImportAHNoteType,
        raise_if_full_sync_required: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = next_deterministic_uuid()
            anki_did = DeckId(next_deterministic_id())

            import_ah_note_type(ankihub_basic_note_type, ah_did)

            updated_note_type = copy.deepcopy(ankihub_basic_note_type)
            new_template = aqt.mw.col.models.new_template("new_template")
            new_template["qfmt"] = "{{Front}} some text"
            aqt.mw.col.models.add_template(updated_note_type, new_template)

            def import_note_type(note_type: NotetypeDict) -> AnkiHubImportResult:
                return self._import_notes(
                    [],
                    is_first_import_of_deck=False,
                    ah_did=ah_did,
                    anki_did=anki_did,
                    note_types={note_type["id"]: note_type},
                    raise_if_full_sync_required=raise_if_full_sync_required,
                )

            if raise_if_full_sync_required:
                with pytest.raises(ChangesRequireFullSyncError):
                    import_note_type(updated_note_type)

                with pytest.raises(ChangesRequireFullSyncError) as changes_require_full_sync_error:
                    import_note_type(updated_note_type)

                assert changes_require_full_sync_error.value.affected_note_type_ids == {updated_note_type["id"]}
            else:
                import_result = import_note_type(updated_note_type)
                assert len(import_result.created_nids) == 0
                assert len(import_result.updated_nids) == 0
                assert len(import_result.deleted_nids) == 0

                note_type = aqt.mw.col.models.get(NotetypeId(updated_note_type["id"]))
                assert len(note_type["tmpls"]) == len(ankihub_basic_note_type["tmpls"]) + 1
                assert note_type["tmpls"][-1]["name"] == "new_template"

    @pytest.mark.parametrize(
        "raise_if_full_sync_required",
        [True, False],
    )
    def test_import_note_with_changed_note_type(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        next_deterministic_id: Callable[[], int],
        ankihub_basic_note_type: NotetypeDict,
        import_ah_note: ImportAHNote,
        raise_if_full_sync_required: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = next_deterministic_uuid()
            anki_did = DeckId(next_deterministic_id())

            note_info = NoteInfoFactory.create()
            import_ah_note(note_data=note_info, ah_did=ah_did)

            new_note_type = create_copy_of_note_type(aqt.mw, ankihub_basic_note_type)
            note_info.mid = new_note_type["id"]

            def import_note(note_info: NoteInfo) -> AnkiHubImportResult:
                return self._import_notes(
                    [note_info],
                    is_first_import_of_deck=False,
                    ah_did=ah_did,
                    anki_did=anki_did,
                    note_types={new_note_type["id"]: new_note_type},
                    raise_if_full_sync_required=raise_if_full_sync_required,
                )

            if raise_if_full_sync_required:
                with pytest.raises(ChangesRequireFullSyncError) as changes_require_full_sync_error:
                    import_note(note_info)

                assert changes_require_full_sync_error.value.affected_note_type_ids == {new_note_type["id"]}
            else:
                import_result = import_note(note_info)
                assert len(import_result.created_nids) == 0
                assert len(import_result.updated_nids) == 0
                assert len(import_result.deleted_nids) == 0

    def test_with_clear_ah_note_types_before_import(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note_type: ImportAHNoteType,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            note_type = import_ah_note_type(ah_did=ah_did, force_new=True)

            # One note type was added for install_ah_deck, and one for import_ah_note_type
            assert len(ankihub_db.note_types_for_ankihub_deck(ah_did)) == 2

            import_result = self._import_notes(
                [],
                is_first_import_of_deck=False,
                ah_did=ah_did,
                anki_did=config.deck_config(ah_did).anki_id,
                note_types={note_type["id"]: note_type},
                clear_ah_note_types_before_import=True,
            )

            # Note types not in the import are removed
            assert ankihub_db.note_types_for_ankihub_deck(ah_did) == [note_type]

            assert len(import_result.created_nids) == 0
            assert len(import_result.updated_nids) == 0
            assert len(import_result.deleted_nids) == 0

    def test_import_note_with_missing_fields(
        self,
        anki_session_with_addon_data: AnkiSession,
        ankihub_basic_note_type: NotetypeDict,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        with anki_session_with_addon_data.profile_loaded():
            anki_nid = NoteId(1)
            mid = ankihub_basic_note_type["id"]
            ah_did = next_deterministic_uuid()
            note_info = NoteInfoFactory.create(
                anki_nid=anki_nid,
                mid=mid,
                fields=[Field(name="Front", value="f")],
            )
            self._import_notes(
                [note_info],
                is_first_import_of_deck=True,
                ah_did=ah_did,
                note_types={mid: ankihub_basic_note_type},
            )
            # Fields missing from source note are treated as empty fields
            expected_note_info = NoteInfoFactory.create(
                ah_nid=note_info.ah_nid,
                anki_nid=anki_nid,
                mid=mid,
                fields=[
                    Field(name="Front", value="f"),
                    Field(name="Back", value=""),
                ],
            )
            assert ankihub_db.note_data(anki_nid) == expected_note_info

    def test_missing_fields_are_cleared(
        self,
        anki_session_with_addon_data: AnkiSession,
        ankihub_basic_note_type: NotetypeDict,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        with anki_session_with_addon_data.profile_loaded():
            anki_nid = NoteId(1)
            mid = ankihub_basic_note_type["id"]
            ah_did = next_deterministic_uuid()
            # Import a note with contents in the Back field
            note_info = NoteInfoFactory.create(
                anki_nid=anki_nid,
                mid=mid,
                fields=[
                    Field(name="Front", value="f"),
                    Field(name="Back", value="b"),
                ],
            )
            self._import_notes(
                [note_info],
                is_first_import_of_deck=True,
                ah_did=ah_did,
                note_types={mid: ankihub_basic_note_type},
            )
            # Import the note again with a missing Back field
            note_info = NoteInfoFactory.create(
                anki_nid=anki_nid,
                mid=mid,
                fields=[Field(name="Front", value="f")],
            )
            self._import_notes(
                [note_info],
                is_first_import_of_deck=False,
                ah_did=ah_did,
                note_types={mid: ankihub_basic_note_type},
            )
            # Old contents of the Back field should be cleared
            expected_note_info = NoteInfoFactory.create(
                ah_nid=note_info.ah_nid,
                anki_nid=anki_nid,
                mid=mid,
                fields=[
                    Field(name="Front", value="f"),
                    Field(name="Back", value=""),
                ],
            )
            assert ankihub_db.note_data(anki_nid) == expected_note_info

    def _import_notes(
        self,
        ah_notes: List[NoteInfo],
        ah_did: uuid.UUID,
        is_first_import_of_deck: bool,
        behavior_on_remote_note_deleted: BehaviorOnRemoteNoteDeleted = BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
        anki_did: Optional[DeckId] = None,
        note_types: Dict[NotetypeId, NotetypeDict] = {},
        raise_if_full_sync_required: bool = False,
        clear_ah_note_types_before_import: bool = False,
    ) -> AnkiHubImportResult:
        """Helper function to use the AnkiHubImporter to import notes with default arguments."""
        ankihub_importer = AnkiHubImporter()
        import_result = ankihub_importer.import_ankihub_deck(
            ankihub_did=ah_did,
            notes=ah_notes,
            deck_name="test",
            anki_did=anki_did,
            is_first_import_of_deck=is_first_import_of_deck,
            behavior_on_remote_note_deleted=behavior_on_remote_note_deleted,
            note_types=note_types,
            protected_fields={},
            protected_tags=[],
            suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
            suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
            raise_if_full_sync_required=raise_if_full_sync_required,
            clear_ah_note_types_before_import=clear_ah_note_types_before_import,
        )
        return import_result


def assert_that_only_ankihub_sample_deck_info_in_database(ah_did: uuid.UUID):
    assert ankihub_db.ankihub_dids() == [ah_did]
    assert len(ankihub_db.anki_nids_for_ankihub_deck(ah_did)) == 3


def create_copy_of_note_type(mw: AnkiQt, note_type: NotetypeDict) -> NotetypeDict:
    new_model = copy.deepcopy(note_type)
    new_model["id"] = 0
    changes = mw.col.models.add_dict(new_model)
    mid = NotetypeId(changes.id)
    result = mw.col.models.get(mid)
    return result


class TestAnkiHubImporterSuspendNewCardsOfExistingNotesOption:
    @pytest.mark.parametrize(
        "option_value, existing_card_suspended, expected_new_card_suspended",
        [
            # Always suspend new cards
            (SuspendNewCardsOfExistingNotes.ALWAYS, False, True),
            (SuspendNewCardsOfExistingNotes.ALWAYS, True, True),
            # Never suspend new cards
            (SuspendNewCardsOfExistingNotes.NEVER, True, False),
            (SuspendNewCardsOfExistingNotes.NEVER, False, False),
            # Suspend new cards if existing sibling cards are suspended
            (SuspendNewCardsOfExistingNotes.IF_SIBLINGS_SUSPENDED, True, True),
            (SuspendNewCardsOfExistingNotes.IF_SIBLINGS_SUSPENDED, False, False),
        ],
    )
    def test_suspend_new_cards_of_existing_notes_option(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        option_value: SuspendNewCardsOfExistingNotes,
        existing_card_suspended: bool,
        expected_new_card_suspended: bool,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            ah_did = install_ah_deck()
            config.set_suspend_new_cards_of_existing_notes(ah_did, option_value)

            ah_nid = next_deterministic_uuid()
            old_card, new_card = self._create_and_update_note_with_new_card(
                ah_did=ah_did,
                ah_nid=ah_nid,
                existing_card_suspended=existing_card_suspended,
                import_ah_note=import_ah_note,
            )

            # Assert the old card has the same suspension state as before
            assert old_card.queue == (QUEUE_TYPE_SUSPENDED if existing_card_suspended else QUEUE_TYPE_NEW)

            # Assert the new card is suspended or not suspended depending on the option value
            assert new_card.queue == (QUEUE_TYPE_SUSPENDED if expected_new_card_suspended else QUEUE_TYPE_NEW)

    def _create_and_update_note_with_new_card(
        self,
        ah_did: uuid.UUID,
        ah_nid: uuid.UUID,
        existing_card_suspended: bool,
        import_ah_note: ImportAHNote,
    ) -> Tuple[Card, Card]:
        # Create a cloze note with one card, optionally suspend the existing card,
        # then update the note, adding a new cloze, which results in a new card
        # getting created for the added cloze.
        # Return the old and new card.

        ankihub_cloze = create_or_get_ah_version_of_note_type(aqt.mw, aqt.mw.col.models.by_name("Cloze"))

        note = aqt.mw.col.new_note(ankihub_cloze)
        note["Text"] = "{{c1::foo}}"
        aqt.mw.col.add_note(note, DeckId(0))

        if existing_card_suspended:
            # Suspend the only card of the note
            card = note.cards()[0]
            card.queue = QUEUE_TYPE_SUSPENDED
            card.flush()

        # Update the note using the AnkiHub importer
        note_data = NoteInfoFactory.create(
            anki_nid=note.id,
            ah_nid=ah_nid,
            fields=[Field(name="Text", value="{{c1::foo}} {{c2::bar}}")],
            mid=ankihub_cloze["id"],
        )
        import_ah_note(note_data=note_data, mid=ankihub_cloze["id"], ah_did=ah_did)

        updated_note = aqt.mw.col.get_note(note.id)

        assert len(updated_note.cards()) == 2  # one existing and one new card

        # The id is a timestamp, so the old card has a lower id than the new card
        old_card = min(updated_note.cards(), key=lambda c: c.id)
        new_card = max(updated_note.cards(), key=lambda c: c.id)

        return old_card, new_card


class TestAnkiHubImporterSuspendNewCardsOfNewNotesOption:
    @pytest.mark.parametrize(
        "option_value, expected_new_card_suspended",
        [
            (True, True),
            (False, False),
        ],
    )
    def test_suspend_new_cards_of_new_notes_option(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        option_value: bool,
        expected_new_card_suspended: bool,
    ):
        anki_session = anki_session_with_addon_data
        with anki_session.profile_loaded():
            ah_did = install_ah_deck()
            config.set_suspend_new_cards_of_new_notes(ah_did, option_value)

            note_info = import_ah_note(ah_did=ah_did)
            note = aqt.mw.col.get_note(NoteId(note_info.anki_nid))
            assert len(note.cards()) == 1

            new_card = note.cards()[0]

            # Assert the new card is suspended or not suspended depending on the option value
            assert new_card.queue == (QUEUE_TYPE_SUSPENDED if expected_new_card_suspended else QUEUE_TYPE_NEW)


def test_keep_notes_with_instructions_tag_unsuspended(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
):
    anki_session = anki_session_with_addon_data
    with anki_session.profile_loaded():
        ah_did = install_ah_deck()
        config.set_suspend_new_cards_of_new_notes(ah_did, True)
        note_info = NoteInfoFactory.create(tags=[settings.TAG_FOR_INSTRUCTION_NOTES])
        import_ah_note(ah_did=ah_did, note_data=note_info)
        note = aqt.mw.col.get_note(NoteId(note_info.anki_nid))
        new_card = note.cards()[0]

        assert new_card.queue == QUEUE_TYPE_NEW


def test_keep_starter_notes_unsuspended(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
):
    anki_session = anki_session_with_addon_data
    with anki_session.profile_loaded():
        ah_did = install_ah_deck()
        config.set_suspend_new_cards_of_new_notes(ah_did, True)
        note_info = NoteInfoFactory.create(tags=[settings.TAG_STARTER_NOTES])
        import_ah_note(ah_did=ah_did, note_data=note_info)
        note = aqt.mw.col.get_note(NoteId(note_info.anki_nid))
        new_card = note.cards()[0]

        assert new_card.queue == QUEUE_TYPE_NEW


def test_unsubscribe_from_deck(
    anki_session_with_addon_data: AnkiSession,
    install_sample_ah_deck: InstallSampleAHDeck,
    qtbot: QtBot,
    mocker: MockerFixture,
    requests_mock: Mocker,
):
    with anki_session_with_addon_data.profile_loaded():
        anki_deck_id, ah_did = install_sample_ah_deck()
        deck = aqt.mw.col.decks.get(anki_deck_id)
        mids = ankihub_db.note_types_for_ankihub_deck(ah_did)
        assert len(mids) == 2

        mocker.patch.object(config, "is_logged_in", return_value=True)

        requests_mock.get(
            f"{DEFAULT_API_URL}/decks/subscriptions/",
            status_code=200,
            json=[
                {
                    "deck": {
                        "id": str(ah_did),
                        "name": deck["name"],
                        "owner": 1,
                        "anki_id": anki_deck_id,
                        "csv_last_upload": None,
                        "csv_notes_filename": "",
                        "media_upload_finished": True,
                        "user_relation": "subscriber",
                        "has_note_embeddings": False,
                    }
                }
            ],
        )

        # Check that the note types have modifications before unsubscribing
        assert_ankihub_modifications_in_note_types(mids, should_have_modifications=True, mw=aqt.mw)

        # Open the dialog
        dialog = DeckManagementDialog()

        mocker.patch("ankihub.gui.decks_dialog.ask_user", return_value=True)

        requests_mock.get(f"{DEFAULT_API_URL}/decks/subscriptions/", status_code=200, json=[])
        unsubscribe_from_deck_mock = mocker.patch.object(
            AnkiHubClient,
            "unsubscribe_from_deck",
        )

        # Unsubscribe from the deck
        deck_item = dialog.decks_list.item(0)
        deck_item.setSelected(True)
        qtbot.mouseClick(dialog.unsubscribe_btn, Qt.MouseButton.LeftButton)
        unsubscribe_from_deck_mock.assert_called_once()

        # Check that the deck was removed from the dialog
        assert dialog.decks_list.count() == 0

        # check that note type modifications were removed
        assert_ankihub_modifications_in_note_types(mids, should_have_modifications=False, mw=aqt.mw)

        # check that the deck was removed from the db
        mids = ankihub_db.note_types_for_ankihub_deck(ah_did)
        assert len(mids) == 0

        nids = ankihub_db.anki_nids_for_ankihub_deck(ah_did)
        assert len(nids) == 0


def assert_ankihub_modifications_in_note_types(mids: List[NotetypeId], should_have_modifications: bool, mw: AnkiQt):
    assert all(note_type_contains_field(mw.col.models.get(mid)) == should_have_modifications for mid in mids)
    assert all(
        bool(re.search(ANKIHUB_SNIPPET_RE, mw.col.models.get(mid)["tmpls"][0]["afmt"])) == should_have_modifications
        for mid in mids
    )
    assert all(
        bool(
            re.search(
                ANKIHUB_HTML_END_COMMENT_RE,
                mw.col.models.get(mid)["tmpls"][0][template_side],
            )
        )
        == should_have_modifications
        for template_side in ["qfmt", "afmt"]
        for mid in mids
    )
    assert all(
        bool(re.search(ANKIHUB_CSS_COMMENT_RE, mw.col.models.get(mid)["css"])) == should_have_modifications
        for mid in mids
    )


def import_note_types_for_sample_deck(mw: AnkiQt):
    # import the apkg to get the note types, then delete created decks
    dids_before_import = all_dids()

    file = str(ANKIHUB_SAMPLE_DECK_APKG.absolute())
    importer = AnkiPackageImporter(mw.col, file)
    importer.run()

    dids_after_import = all_dids()
    new_dids = list(dids_after_import - dids_before_import)

    mw.col.decks.remove(new_dids)


class TestPrepareNote:
    def test_prepare_note(
        self,
        anki_session_with_addon_data: AnkiSession,
        create_anki_ah_note: CreateAnkiAHNote,
        ankihub_basic_note_type: NotetypeDict,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        with anki_session_with_addon_data.profile_loaded():
            ankihub_nid = next_deterministic_uuid()

            new_fields = [
                Field(name="Front", value="new front"),
                Field(name="Back", value="new back"),
            ]
            new_tags = ["c", "d"]

            note = create_anki_ah_note(ankihub_nid=ankihub_nid)
            note.tags = ["a", "b"]
            note_was_changed_1 = prepare_note(
                note,
                fields=new_fields,
                tags=new_tags,
                protected_fields={ankihub_basic_note_type["id"]: ["Back"]},
                protected_tags=["a"],
            )
            # assert that the note was modified but the protected fields and tags were not
            assert note_was_changed_1
            assert note["Front"] == "new front"
            assert note["Back"] == "old back"
            assert set(note.tags) == set(["a", "c", "d"])

            # assert that the note was not modified because the same arguments were used on the same note
            note_was_changed_2 = prepare_note(
                note,
                fields=new_fields,
                tags=new_tags,
                protected_fields={ankihub_basic_note_type["id"]: ["Back"]},
                protected_tags=["a"],
            )
            assert not note_was_changed_2
            assert note["Front"] == "new front"
            assert note["Back"] == "old back"
            assert set(note.tags) == set(["a", "c", "d"])

            # assert that addon-internal tags don't get removed
            note = create_anki_ah_note(ankihub_nid=ankihub_nid)
            note.tags = list(ADDON_INTERNAL_TAGS)
            note_was_changed_5 = prepare_note(note, tags=[])
            assert not note_was_changed_5
            assert set(note.tags) == set(ADDON_INTERNAL_TAGS)

            # assert that fields protected by tags are in fact protected
            note = create_anki_ah_note(ankihub_nid=ankihub_nid)
            note.tags = [f"{TAG_FOR_PROTECTING_FIELDS}::Front"]
            note["Front"] = "old front"
            note_was_changed_6 = prepare_note(
                note,
                fields=[Field(name="Front", value="new front")],
            )
            assert not note_was_changed_6
            assert note["Front"] == "old front"

            # assert that fields protected by tags are in fact protected
            note = create_anki_ah_note(ankihub_nid=ankihub_nid)
            note.tags = [f"{TAG_FOR_PROTECTING_FIELDS}::All"]
            note_was_changed_7 = prepare_note(
                note,
                fields=[
                    Field(name="Front", value="new front"),
                    Field(name="Back", value="new back"),
                ],
            )
            assert not note_was_changed_7
            assert note["Front"] == "old front"
            assert note["Back"] == "old back"

            # assert that the tag for protecting all fields works
            note = create_anki_ah_note(ankihub_nid=ankihub_nid)
            note.tags = [f"{TAG_FOR_PROTECTING_FIELDS}::All"]
            note_was_changed_7 = prepare_note(
                note,
                fields=[
                    Field(name="Front", value="new front"),
                    Field(name="Back", value="new back"),
                ],
            )
            assert not note_was_changed_7
            assert note["Front"] == "old front"
            assert note["Back"] == "old back"

            # assert that the note guid is changed
            note = create_anki_ah_note(ankihub_nid=ankihub_nid)
            note_was_changed_8 = prepare_note(
                note,
                guid="new guid",
            )
            assert note_was_changed_8
            assert note.guid == "new guid"

    def test_prepare_note_protect_field_with_spaces(
        self,
        anki_session_with_addon_data: AnkiSession,
        create_anki_ah_note: CreateAnkiAHNote,
        ankihub_basic_note_type: Dict[str, Any],
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        anki_session = anki_session_with_addon_data
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session.mw

            ankihub_nid = next_deterministic_uuid()

            field_name_with_spaces = "Field name with spaces"
            ah_basic_variation = ankihub_basic_note_type.copy()
            ah_basic_variation["id"] = 0
            ah_basic_variation["name"] = "AnkiHub Basic Variation"
            ah_basic_variation["flds"][0]["name"] = field_name_with_spaces
            ah_basic_variation["tmpls"][0]["qfmt"] = ankihub_basic_note_type["tmpls"][0]["qfmt"].replace(
                "Front", field_name_with_spaces
            )
            mw.col.models.add_dict(ah_basic_variation)
            ah_basic_variation = mw.col.models.by_name(ah_basic_variation["name"])
            ah_basic_variation_id = ah_basic_variation["id"]

            # assert that fields with spaces are protected by tags that have spaces replaced by underscores
            note = create_anki_ah_note(
                ankihub_nid=ankihub_nid,
                note_type_id=ah_basic_variation_id,
            )
            note.tags = [f"{TAG_FOR_PROTECTING_FIELDS}::{field_name_with_spaces.replace(' ', '_')}"]
            note_changed = prepare_note(
                note=note,
                ankihub_nid=ankihub_nid,
                fields=[Field(name=field_name_with_spaces, value="new front")],
            )
            assert not note_changed
            assert note[field_name_with_spaces] == "old field name with spaces"

            # assert that field is not protected without this tag (to make sure the test is correct)
            note = create_anki_ah_note(
                ankihub_nid=ankihub_nid,
                note_type_id=ah_basic_variation_id,
            )
            note_changed = prepare_note(
                note=note,
                ankihub_nid=ankihub_nid,
                fields=[Field(name=field_name_with_spaces, value="new front")],
            )
            assert note_changed
            assert note[field_name_with_spaces] == "new front"


def prepare_note(
    note,
    ankihub_nid: Optional[uuid.UUID] = None,
    tags: List[str] = [],
    fields: Optional[List[Field]] = [],
    protected_fields: Optional[Dict] = {},
    protected_tags: List[str] = [],
    guid: Optional[str] = None,
    last_update_type: SuggestionType = SuggestionType.NEW_CONTENT,
):
    if ankihub_nid is None:
        ankihub_nid = note[ANKIHUB_NOTE_TYPE_FIELD_NAME]

    if guid is None:
        guid = note.guid

    # Treat missing fields as unchanged
    for field_name in note.keys():
        field = next((f for f in fields if f.name == field_name), None)
        if not field:
            field = Field(name=field_name, value=note[field_name])
            fields.append(field)

    note_data = NoteInfo(
        ah_nid=ankihub_nid,
        anki_nid=note.id,
        fields=fields,
        tags=tags,
        mid=note.mid,
        guid=guid,
        last_update_type=last_update_type,
    )

    ankihub_importer = AnkiHubImporter()
    result = ankihub_importer._prepare_note_inner(
        note,
        note_data=note_data,
        protected_fields=protected_fields,
        protected_tags=protected_tags,
    )
    return result


class TestCustomSearchNodes:
    def test_use_custom_search_node_in_browser_search(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note: ImportAHNote,
        qtbot: QtBot,
    ):
        setup_browser()
        with anki_session_with_addon_data.profile_loaded():
            # Add an AnkiHub note to the collection
            note_info = NoteInfoFactory.create()
            import_ah_note(note_info)

            # Add a non-AnkiHub note to the collection
            add_basic_anki_note_to_deck(DeckId(1))

            # Search for new AnkiHub notes in the browser using our NewNoteSearchNode
            browser: Browser = dialogs.open("Browser", aqt.mw)
            search_string = f"{NewNoteSearchNode.parameter_name}:"
            browser.search_for(search=search_string)

            # Assert that only the AnkiHub note is in the search results
            browser.table.select_all()
            assert browser.table.get_selected_note_ids() == [note_info.anki_nid]

            # Close the browser to prevent RuntimeErrors getting raised during teardown
            with qtbot.wait_callback() as callback:
                dialogs.closeAll(onsuccess=callback)

    def test_use_custom_search_node_in_browser_search_with_invalid_parameter(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        setup_browser()
        with anki_session_with_addon_data.profile_loaded():
            showWarning_mock = mocker.patch("ankihub.gui.browser.browser.showWarning")

            browser: Browser = dialogs.open("Browser", aqt.mw)
            search_string = f"{NewNoteSearchNode.parameter_name}:invalid-parameter"
            browser.search_for(search=search_string)

            assert showWarning_mock.called

            # Close the browser to prevent RuntimeErrors getting raised during teardown
            with qtbot.wait_callback() as callback:
                dialogs.closeAll(onsuccess=callback)

    def test_ModifiedAfterSyncSearchNode_with_notes(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            install_sample_ah_deck()
            all_nids = mw.col.find_notes("")

            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            assert ModifiedAfterSyncSearchNode(browser, "yes").filter_ids(all_nids) == []
            assert set(ModifiedAfterSyncSearchNode(browser, "no").filter_ids(all_nids)) == set(all_nids)

            # we can't use freeze_time here because note.mod is set by the Rust backend
            sleep(1.1)

            # modify a note - this changes its mod value in the Anki DB
            nid = all_nids[0]
            note = mw.col.get_note(nid)
            note["Front"] = "new front"
            note.flush()

            nids = ModifiedAfterSyncSearchNode(browser, "yes").filter_ids(all_nids)
            assert nids == [nid]

    def test_ModifiedAfterSyncSearchNode_with_cards(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            install_sample_ah_deck()
            all_cids = mw.col.find_cards("")

            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = False

            assert ModifiedAfterSyncSearchNode(browser, "yes").filter_ids(all_cids) == []
            assert set(ModifiedAfterSyncSearchNode(browser, "no").filter_ids(all_cids)) == set(all_cids)

            # we can't use freeze_time here because note.mod is set by the Rust backend
            sleep(1.1)

            # modify a note - this changes its mod value in the Anki DB
            cid = all_cids[0]
            note = mw.col.get_note(mw.col.get_card(cid).nid)
            note["Front"] = "new front"
            note.flush()

            cids = ModifiedAfterSyncSearchNode(browser, "yes").filter_ids(all_cids)
            assert cids == [cid]

    def test_ModifiedAfterSyncSearchNode_excludes_deleted_notes(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            import_ah_note()
            AnkiHubNote.update(last_update_type=SuggestionType.DELETE.value[0]).execute()

            # The note is soft deleted, so it should not be included in the search results
            all_nids = aqt.mw.col.find_notes("")
            assert ModifiedAfterSyncSearchNode(browser, "yes").filter_ids(all_nids) == []
            assert ModifiedAfterSyncSearchNode(browser, "no").filter_ids(all_nids) == []

    def test_UpdatedInTheLastXDaysSearchNode(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            install_sample_ah_deck()

            all_nids = mw.col.find_notes("")

            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            assert UpdatedInTheLastXDaysSearchNode(browser, "1").filter_ids(all_nids) == all_nids
            assert UpdatedInTheLastXDaysSearchNode(browser, "2").filter_ids(all_nids) == all_nids

            yesterday_timestamp = int((datetime.now() - timedelta(days=1)).timestamp())
            AnkiHubNote.update(mod=yesterday_timestamp).execute()

            assert UpdatedInTheLastXDaysSearchNode(browser, "1").filter_ids(all_nids) == []
            assert UpdatedInTheLastXDaysSearchNode(browser, "2").filter_ids(all_nids) == all_nids

    def test_NewNoteSearchNode(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            import_note_types_for_sample_deck(mw)
            notes_data = ankihub_sample_deck_notes_data()
            notes_data[0].last_update_type = None
            notes_data[1].last_update_type = None
            notes_data[2].last_update_type = SuggestionType.OTHER

            ankihub_models = {m["id"]: m for m in mw.col.models.all() if "/" in m["name"]}
            ah_did = next_deterministic_uuid()
            AnkiHubImporter().import_ankihub_deck(
                ankihub_did=ah_did,
                notes=notes_data,
                note_types=ankihub_models,
                protected_fields={},
                protected_tags=[],
                deck_name="Test-Deck",
                is_first_import_of_deck=True,
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
                suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
            )

            all_nids = mw.col.find_notes("")

            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            # notes without a last_update_type are new
            assert NewNoteSearchNode(browser, "").filter_ids(all_nids) == [
                notes_data[0].anki_nid,
                notes_data[1].anki_nid,
            ]

    def test_SuggestionTypeSearchNode(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            import_note_types_for_sample_deck(mw)
            notes_data = ankihub_sample_deck_notes_data()
            notes_data[0].last_update_type = SuggestionType.NEW_CONTENT
            notes_data[1].last_update_type = SuggestionType.NEW_CONTENT
            notes_data[2].last_update_type = SuggestionType.SPELLING_GRAMMATICAL

            ankihub_models = {m["id"]: m for m in mw.col.models.all() if "/" in m["name"]}
            ah_did = next_deterministic_uuid()
            AnkiHubImporter().import_ankihub_deck(
                ankihub_did=ah_did,
                notes=notes_data,
                note_types=ankihub_models,
                protected_fields={},
                protected_tags=[],
                deck_name="Test-Deck",
                behavior_on_remote_note_deleted=BehaviorOnRemoteNoteDeleted.NEVER_DELETE,
                suspend_new_cards_of_new_notes=DeckConfig.suspend_new_cards_of_new_notes_default(ah_did),
                suspend_new_cards_of_existing_notes=DeckConfig.suspend_new_cards_of_existing_notes_default(),
                is_first_import_of_deck=True,
            )

            all_nids = mw.col.find_notes("")

            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            assert SuggestionTypeSearchNode(browser, SuggestionType.NEW_CONTENT.value[0]).filter_ids(all_nids) == [
                notes_data[0].anki_nid,
                notes_data[1].anki_nid,
            ]
            assert SuggestionTypeSearchNode(browser, SuggestionType.SPELLING_GRAMMATICAL.value[0]).filter_ids(
                all_nids
            ) == [notes_data[2].anki_nid]

    def test_UpdatedSinceLastReviewSearchNode(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            install_sample_ah_deck()

            all_nids = mw.col.find_notes("")

            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            assert UpdatedSinceLastReviewSearchNode(browser, "").filter_ids(all_nids) == []

            # Add a review entry for a card to the database.
            nid = all_nids[0]
            note = mw.col.get_note(nid)
            cid = note.card_ids()[0]

            record_review(cid, time_of_review_ms=1 * 1000)

            # Update the mod time in the ankihub database to simulate a note update.
            AnkiHubNote.update(mod=2).where(AnkiHubNote.anki_note_id == nid).execute()

            # Check that the note of the card is now included in the search results.
            assert UpdatedSinceLastReviewSearchNode(browser, "").filter_ids(all_nids) == [nid]

            # Add another review entry for the card to the database.
            record_review(cid, time_of_review_ms=3 * 1000)

            # Check that the note of the card is not included in the search results anymore.
            assert UpdatedSinceLastReviewSearchNode(browser, "").filter_ids(all_nids) == []

    def test_AnkiHubNoteSearchNode_yes(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note: ImportAHNote,
        add_anki_note: AddAnkiNote,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_note_1 = import_ah_note()
            add_anki_note()

            # Add a deleted note the ankihub database. It should be included in the search results.
            ah_note_2 = import_ah_note()
            AnkiHubNote.update(last_update_type=SuggestionType.DELETE.value[0]).where(
                AnkiHubNote.ankihub_note_id == ah_note_2.ah_nid
            ).execute()

            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            all_nids = aqt.mw.col.find_notes("")
            assert AnkiHubNoteSearchNode(browser, "yes").filter_ids(all_nids) == [
                ah_note_1.anki_nid,
                ah_note_2.anki_nid,
            ]

    def test_AnkiHubNoteSearchNode_no(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note: ImportAHNote,
        add_anki_note: AddAnkiNote,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            import_ah_note()
            note = add_anki_note()

            all_nids = aqt.mw.col.find_notes("")
            assert AnkiHubNoteSearchNode(browser, "no").filter_ids(all_nids) == [note.id]

    def test_AnkiHubNoteSearchNode_invalid_value(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            all_nids = aqt.mw.col.find_notes("")
            with pytest.raises(
                ValueError,
                match=rf"Invalid value for {AnkiHubNoteSearchNode.parameter_name}.+",
            ):
                AnkiHubNoteSearchNode(browser, "invalid").filter_ids(all_nids)

    def test_AnkiHubNoteTypeSearchNode_yes(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note: ImportAHNote,
        add_anki_note: AddAnkiNote,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_note = import_ah_note()
            # A note on a non-AnkiHub note type should be excluded.
            add_anki_note()

            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            all_nids = aqt.mw.col.find_notes("")
            assert AnkiHubNoteTypeSearchNode(browser, "yes").filter_ids(all_nids) == [ah_note.anki_nid]

    def test_AnkiHubNoteTypeSearchNode_no(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note: ImportAHNote,
        add_anki_note: AddAnkiNote,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            import_ah_note()
            note = add_anki_note()

            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            all_nids = aqt.mw.col.find_notes("")
            assert AnkiHubNoteTypeSearchNode(browser, "no").filter_ids(all_nids) == [note.id]

    def test_AnkiHubNoteTypeSearchNode_invalid_value(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            all_nids = aqt.mw.col.find_notes("")
            with pytest.raises(
                ValueError,
                match=rf"Invalid value for {AnkiHubNoteTypeSearchNode.parameter_name}.+",
            ):
                AnkiHubNoteTypeSearchNode(browser, "invalid").filter_ids(all_nids)

    def test_not_on_ankihub_composed_search(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note: ImportAHNote,
        add_anki_note: AddAnkiNote,
        mocker: MockerFixture,
    ):
        # Mirrors the "Not on AnkiHub" sidebar entry, which ANDs ankihub_note_type:yes with
        # ankihub_note:no. The result should be exactly the notes on a registered AnkiHub note
        # type that aren't yet in the AnkiHub DB - i.e. the notes the user can suggest as new.
        with anki_session_with_addon_data.profile_loaded():
            ah_note = import_ah_note()
            ah_note_type = aqt.mw.col.models.get(NotetypeId(ah_note.mid))

            # New local note on the registered AnkiHub note type, not yet in the AnkiHub DB.
            not_on_ankihub_note = add_anki_note(note_type=ah_note_type)
            # Note on a non-AnkiHub note type - must be excluded (it can't be suggested).
            add_anki_note()

            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = True

            all_nids = aqt.mw.col.find_notes("")
            type_yes = AnkiHubNoteTypeSearchNode(browser, "yes").filter_ids(all_nids)
            composed = AnkiHubNoteSearchNode(browser, "no").filter_ids(type_yes)
            assert composed == [not_on_ankihub_note.id]

    def test_AnkiHubNoteTypeSearchNode_cards_mode(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note: ImportAHNote,
        add_anki_note: AddAnkiNote,
        mocker: MockerFixture,
    ):
        # In cards mode the node receives/returns card ids, mapping through notes internally.
        with anki_session_with_addon_data.profile_loaded():
            ah_note = import_ah_note()
            add_anki_note()  # non-AnkiHub note type, excluded

            browser = mocker.Mock()
            browser.table.is_notes_mode.return_value = False

            all_cids = aqt.mw.col.find_cards("")
            ah_cids = aqt.mw.col.db.list(f"SELECT id FROM cards WHERE nid = {ah_note.anki_nid}")
            assert sorted(AnkiHubNoteTypeSearchNode(browser, "yes").filter_ids(all_cids)) == sorted(ah_cids)


class TestBrowserTreeView:
    # without this mark the test sometime fails on clean-up
    @pytest.mark.qt_no_exception_capture
    def test_ankihub_items_exist_and_work(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_sample_ah_deck: InstallSampleAHDeck,
    ):
        config.public_config["sync_on_startup"] = False
        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            install_sample_ah_deck()

            browser: Browser = dialogs.open("Browser", mw)

            qtbot.wait(500)
            sidebar: SidebarTreeView = browser.sidebar
            ankihub_item: SidebarItem = sidebar.model().root.children[0]
            assert "AnkiHub" in ankihub_item.name

            # assert that all children of the ankihub_item exist
            ankihub_child_item_names = [item.name for item in ankihub_item.children]
            assert ankihub_child_item_names == [
                "On AnkiHub",
                "Not on AnkiHub ⓘ",
                "Modified After Sync",
                "Not Modified After Sync",
                "Updated Today",
                "Updated Since Last Review",
                "Deleted Notes",
            ]

            updated_today_item = ankihub_item.children[4]
            assert updated_today_item.name == "Updated Today"
            updated_today_child_item_names = [item.name for item in updated_today_item.children]
            assert updated_today_child_item_names == [
                "New Note",
                *[x.value[1] for x in SuggestionType],
            ]

            # click on the first item
            with_ankihub_id_item = ankihub_item.children[0]
            sidebar._on_search(sidebar.model().index_for_item(with_ankihub_id_item))
            qtbot.wait(500)

            # assert that expected number of notes shows up
            browser.table.select_all()
            nids = browser.table.get_selected_note_ids()
            assert len(nids) == 3

    # without this mark the test sometime fails on clean-up
    @pytest.mark.qt_no_exception_capture
    def test_not_on_ankihub_item_has_interactive_tooltip(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_sample_ah_deck: InstallSampleAHDeck,
    ):
        config.public_config["sync_on_startup"] = False
        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw
            install_sample_ah_deck()

            browser: Browser = dialogs.open("Browser", mw)
            qtbot.wait(500)
            sidebar: SidebarTreeView = browser.sidebar
            ankihub_item: SidebarItem = sidebar.model().root.children[0]

            # The "Not on AnkiHub" item opts into the interactive (clickable-link) tooltip.
            not_on_ankihub_item = ankihub_item.children[1]
            assert not_on_ankihub_item.name == "Not on AnkiHub ⓘ"
            tooltip_html = getattr(not_on_ankihub_item, RICH_TOOLTIP_ATTR, None)
            assert tooltip_html is not None
            assert "community.ankihub.net/t/how-to-suggest-a-new-note" in tooltip_html

            # The interactive tooltip is installed (idempotently) on the sidebar.
            tooltip = getattr(sidebar, "_ankihub_tooltip", None)
            assert isinstance(tooltip, RichTooltip)

    # without this mark the test sometime fails on clean-up
    @pytest.mark.qt_no_exception_capture
    def test_contains_ankihub_tag_items(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_sample_ah_deck: InstallSampleAHDeck,
    ):
        config.public_config["sync_on_startup"] = False
        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            install_sample_ah_deck()

            notes = mw.col.find_notes("")
            note = mw.col.get_note(notes[0])

            # add ankihub tags to a note
            # when no notes have the tag, the related ankihub tag tree item will not exist
            note.tags = [TAG_FOR_PROTECTING_FIELDS, SUBDECK_TAG, TAG_FOR_OPTIONAL_TAGS]
            note.flush()

            browser: Browser = dialogs.open("Browser", mw)

            qtbot.wait(500)
            sidebar: SidebarTreeView = browser.sidebar
            ankihub_item: SidebarItem = sidebar.model().root.children[0]
            assert "AnkiHub" in ankihub_item.name

            # assert that all children of the ankihub_item exist
            item_names = [item.name for item in ankihub_item.children]
            assert item_names == [
                "On AnkiHub",
                "Not on AnkiHub ⓘ",
                "Modified After Sync",
                "Not Modified After Sync",
                "Updated Today",
                "Updated Since Last Review",
                "Deleted Notes",
                TAG_FOR_OPTIONAL_TAGS,
                TAG_FOR_PROTECTING_FIELDS,
                SUBDECK_TAG,
            ]


# without this mark the test sometime fails on clean-up
@pytest.mark.qt_no_exception_capture
def test_browser_custom_columns(
    anki_session_with_addon_data: AnkiSession,
    qtbot: QtBot,
    install_sample_ah_deck: InstallSampleAHDeck,
):
    config.public_config["sync_on_startup"] = False
    entry_point.run()

    with anki_session_with_addon_data.profile_loaded():
        mw = anki_session_with_addon_data.mw

        install_sample_ah_deck()

        notes_data = ankihub_sample_deck_notes_data()

        browser: Browser = dialogs.open("Browser", mw)
        browser.search_for("")
        qtbot.wait(500)

        browser.table.select_all()
        nids = browser.table.get_selected_note_ids()
        assert len(nids) == len(notes_data) == 3

        # enable all custom columns
        for custom_column in custom_columns:
            browser.table._on_column_toggled(True, custom_column.builtin_column.key)

        qtbot.wait(500)

        # compare the custom column values with the expected values for the first row
        current_row = browser.table._model.get_row(browser.table._current())
        custom_column_cells = current_row.cells[4:]
        custom_column_cells_texts = [cell.text for cell in custom_column_cells]
        assert custom_column_cells_texts == [
            str(notes_data[0].ah_nid),
            "No",
            "No",
        ]


class TestBrowserContextMenu:
    def test_ankihub_actions_are_added_to_the_browser_context_menu(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        qtbot: QtBot,
    ):
        with anki_session_with_addon_data.profile_loaded():
            note_info = NoteInfoFactory.create()
            ah_did = install_ah_deck()
            import_ah_note(note_info, ah_did=ah_did)

            menu = self.open_browser_context_menu_with_one_note_selected()

            # Get the texts of the actions in the menu
            actions = [action for action in menu.actions() if not action.isSeparator()]
            texts = [action.text() for action in actions]

            expected_texts = [
                "ANKIHUB",
                "Bulk suggest notes",
                "Suggest to delete note",
                "Protect fields",
                "Reset local changes",
                "Suggest Optional Tags",
                "Copy Anki Note ID to clipboard",
                "Copy AnkiHub Note ID to clipboard",
                "AI Chatbot",
            ]

            assert texts == expected_texts

            # Close the browser to prevent RuntimeErrors getting raised during teardown
            with qtbot.wait_callback() as callback:
                dialogs.closeAll(onsuccess=callback)

    def open_browser_context_menu_with_one_note_selected(self, anki_nid: Optional[NoteId] = None) -> QMenu:
        """Returns a menu with just our context menu actions.
        If anki_nid is provided, it will select the note with that ID in the browser,
        otherwise it will select some random note."""

        # Set up our browser modifications, open the browser and select a note
        setup_browser()
        browser: Browser = dialogs.open("Browser", aqt.mw)
        browser.search_for(search="")  # The empty search matches all notes
        cids = aqt.mw.col.find_cards(f"nid:{anki_nid}") if anki_nid else aqt.mw.col.find_cards("")
        if cids:
            browser.table.select_single_card(cids[0])

        # Call Anki's hooks for the context menu and let it add the actions to a menu
        menu = QMenu()
        browser_will_show_context_menu(browser=browser, menu=menu)

        return menu

    @pytest.mark.parametrize(
        "action_text, expected_change_type_text",
        [
            # The suggestion type which is selected by default is UPDATED_CONTENT
            ("Bulk suggest notes", SuggestionType.UPDATED_CONTENT.value[1]),
            # When the user uses the "Suggest to delete note" action, the suggestion type is DELETE
            ("Suggest to delete note", SuggestionType.DELETE.value[1]),
        ],
    )
    def test_note_suggestion_actions(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        latest_instance_tracker: LatestInstanceTracker,
        qtbot: QtBot,
        action_text: str,
        expected_change_type_text: str,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_info = NoteInfoFactory.create()
            import_ah_note(note_info, ah_did=ah_did)

            menu = self.open_browser_context_menu_with_one_note_selected()

            latest_instance_tracker.track(SuggestionDialog)

            # Trigger the action
            action: QAction = next(action for action in menu.actions() if action.text() == action_text)
            action.trigger()

            # Assert the suggestion dialog was opened with the right suggestion type
            dialog: SuggestionDialog = latest_instance_tracker.get_latest_instance(SuggestionDialog)
            assert dialog.isVisible()
            assert dialog.change_type_select.currentText() == expected_change_type_text

            # Close the browser to prevent RuntimeErrors getting raised during teardown
            with qtbot.wait_callback() as callback:
                dialogs.closeAll(onsuccess=callback)

    @pytest.mark.parametrize(
        "action_text, expected_note_attribute_in_clipboard",
        [
            ("Copy Anki Note ID to clipboard", "anki_nid"),
            ("Copy AnkiHub Note ID to clipboard", "ah_nid"),
        ],
    )
    def test_copy_nid_actions(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
        qtbot: QtBot,
        action_text: str,
        expected_note_attribute_in_clipboard: str,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            note_info = NoteInfoFactory.create()
            import_ah_note(note_info, ah_did=ah_did)

            menu = self.open_browser_context_menu_with_one_note_selected(anki_nid=NoteId(note_info.anki_nid))

            # Trigger the action
            action: QAction = next(action for action in menu.actions() if action.text() == action_text)
            clipboard = aqt.mw.app.clipboard()
            clipboard_setText_mock = mocker.patch.object(clipboard, "setText")
            action.trigger()

            # Assert that the clipboard contains the expected nid
            qtbot.wait_until(lambda: clipboard_setText_mock.called)

            expected_clipboard_text = str(getattr(note_info, expected_note_attribute_in_clipboard))
            clipboard_setText_mock.assert_called_once_with(expected_clipboard_text)

            # Close the browser to prevent RuntimeErrors getting raised during teardown
            with qtbot.wait_callback() as callback:
                dialogs.closeAll(onsuccess=callback)


@pytest.mark.qt_no_exception_capture
@pytest.mark.parametrize(
    "field_names_to_protect, expected_tag",
    [
        ({"Front"}, f"{TAG_FOR_PROTECTING_FIELDS}::Front"),
        ({"Front", "Back"}, f"{TAG_FOR_PROTECTING_ALL_FIELDS}"),
    ],
)
def test_protect_fields_action(
    anki_session_with_addon_data: AnkiSession,
    install_sample_ah_deck: InstallSampleAHDeck,
    mocker: MockerFixture,
    qtbot: QtBot,
    field_names_to_protect: Set[str],
    expected_tag: str,
):
    with anki_session_with_addon_data.profile_loaded():
        mw = anki_session_with_addon_data.mw

        install_sample_ah_deck()

        # Open the browser
        browser: Browser = dialogs.open("Browser", mw)

        # Patch gui function choose_subset to return the fields to protect
        mocker.patch(
            "ankihub.gui.browser.browser.choose_subset",
            return_value=field_names_to_protect,
        )

        # Call the action for a note
        nids = mw.col.find_notes("Front:*")
        nid = nids[0]
        _on_protect_fields_action(browser, [nid])

        # Assert that the note has the expected tag
        def assert_note_has_expected_tag():
            note = mw.col.get_note(nid)
            assert expected_tag in note.tags

        qtbot.wait_until(assert_note_has_expected_tag)


@pytest.mark.qt_no_exception_capture
def test_protect_fields_action_preserves_per_note_tag_on_globally_protected_field(
    anki_session_with_addon_data: AnkiSession,
    install_sample_ah_deck: InstallSampleAHDeck,
    mocker: MockerFixture,
    qtbot: QtBot,
):
    # When the user opens Protect Fields and edits a non-globally-protected field,
    # any pre-existing per-note AnkiHub_Protect::<globally-protected-field> tag must
    # survive the strip-and-rewrite. choose_subset excludes locked choices from its
    # return value; _on_protect_fields_action preserves them explicitly before the
    # rewrite so the user's authored intent survives a later removal of global
    # protection.
    with anki_session_with_addon_data.profile_loaded():
        mw = anki_session_with_addon_data.mw

        _anki_did, ah_did = install_sample_ah_deck()

        # Pick a note, add a per-note Front tag, mark Front as globally protected.
        nid = mw.col.find_notes("Front:*")[0]
        note = mw.col.get_note(nid)
        front_tag = f"{TAG_FOR_PROTECTING_FIELDS}::Front"
        back_tag = f"{TAG_FOR_PROTECTING_FIELDS}::Back"
        note.tags.append(front_tag)
        mw.col.update_note(note)
        config.set_globally_protected_fields(ah_did, {note.mid: ["Front"]})

        # Mock choose_subset to return only Back — mirrors the real dialog excluding
        # the locked Front from its return value.
        mocker.patch(
            "ankihub.gui.browser.browser.choose_subset",
            return_value={"Back"},
        )

        browser: Browser = dialogs.open("Browser", mw)
        _on_protect_fields_action(browser, [nid])

        def assert_both_tags_present():
            tags = mw.col.get_note(nid).tags
            assert front_tag in tags, "per-note Front tag was dropped (preservation regression)"
            assert back_tag in tags, "Back tag from the dialog selection was not applied"

        qtbot.wait_until(assert_both_tags_present)


class TestDeckManagementDialog:
    @pytest.mark.parametrize(
        "nightmode",
        [True, False],
    )
    def test_basic(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        mocker: MockerFixture,
        nightmode: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            deck_name = "Test Deck"
            ah_did = install_ah_deck(ah_deck_name=deck_name)
            anki_did = config.deck_config(ah_did).anki_id

            mocker.patch.object(
                AnkiHubClient,
                "get_deck_subscriptions",
                return_value=[DeckFactory.create(ah_did=ah_did, anki_did=anki_did, name=deck_name)],
            )

            theme_manager.night_mode = nightmode

            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()

            assert dialog.decks_list.count() == 1

            # Select a deck from the list
            dialog.decks_list.setCurrentRow(0)
            qtbot.wait(200)

            deck_name = config.deck_config(ah_did).name
            assert deck_name in dialog.deck_name_label.text()

    def test_auto_refresh_selects_newly_added_deck(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            existing_deck_name = "Existing Deck"
            ah_did = install_ah_deck(ah_deck_name=existing_deck_name)
            anki_did = config.deck_config(ah_did).anki_id
            existing_deck = DeckFactory.create(ah_did=ah_did, anki_did=anki_did, name=existing_deck_name)

            mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[existing_deck])

            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()
            assert dialog.decks_list.count() == 1

            # A new deck appears, as if the user subscribed to it on the web. Nothing
            # is selected yet, so the single new deck is auto-selected.
            new_deck = DeckFactory.create(ah_did=uuid.uuid4(), name="Newly Subscribed Deck")
            dialog._apply_fetched_subscriptions([existing_deck, new_deck])

            assert dialog.decks_list.count() == 2
            # The single newly-added deck is auto-selected so its panel is surfaced.
            assert dialog._selected_ah_did() == new_deck.ah_did

    def test_auto_refresh_selects_last_added_when_multiple_decks_added(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
    ):
        """When the user subscribes to several decks on the web before returning,
        auto-select the one that appears last in the server response — the closest
        proxy we have for 'last added' since Deck carries no subscription timestamp.
        """
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            existing_deck_name = "Existing Deck"
            ah_did = install_ah_deck(ah_deck_name=existing_deck_name)
            anki_did = config.deck_config(ah_did).anki_id
            existing_deck = DeckFactory.create(ah_did=ah_did, anki_did=anki_did, name=existing_deck_name)

            mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[existing_deck])

            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()
            assert dialog.decks_list.count() == 1

            # Two new decks appear at once, with nothing selected. Give the deck that
            # comes LAST in the response the LOWER ah_did, so a passing assertion can
            # only be explained by "last in response" — not by first-in-response or by
            # any id/set ordering.
            new_deck_first = DeckFactory.create(ah_did=uuid.UUID(int=2), name="Newly Subscribed Deck A")
            new_deck_last = DeckFactory.create(ah_did=uuid.UUID(int=1), name="Newly Subscribed Deck B")
            dialog._apply_fetched_subscriptions([existing_deck, new_deck_first, new_deck_last])

            assert dialog.decks_list.count() == 3
            # The deck appearing last in the response is auto-selected.
            assert dialog._selected_ah_did() == new_deck_last.ah_did

    def test_auto_refresh_keeps_existing_selection_when_deck_added(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            existing_deck_name = "Existing Deck"
            ah_did = install_ah_deck(ah_deck_name=existing_deck_name)
            anki_did = config.deck_config(ah_did).anki_id
            existing_deck = DeckFactory.create(ah_did=ah_did, anki_did=anki_did, name=existing_deck_name)

            mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[existing_deck])

            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()
            # The user has a deck selected (e.g. is configuring it).
            dialog.decks_list.setCurrentRow(0)
            qtbot.wait(200)
            assert dialog._selected_ah_did() == ah_did

            # A new deck appears while the user has a selection -> the selection must
            # not be stolen (a refresh could otherwise retarget an in-progress workflow).
            new_deck = DeckFactory.create(ah_did=uuid.uuid4(), name="Newly Subscribed Deck")
            dialog._apply_fetched_subscriptions([existing_deck, new_deck])

            assert dialog.decks_list.count() == 2
            assert dialog._selected_ah_did() == ah_did

    def test_auto_refresh_is_noop_when_subscriptions_unchanged(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            deck_name = "Test Deck"
            ah_did = install_ah_deck(ah_deck_name=deck_name)
            anki_did = config.deck_config(ah_did).anki_id
            deck = DeckFactory.create(ah_did=ah_did, anki_did=anki_did, name=deck_name)

            mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[deck])

            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()
            dialog.decks_list.setCurrentRow(0)
            qtbot.wait(200)

            populate_spy = mocker.spy(dialog, "_populate_decks_list")

            # The same set of subscriptions must not trigger a rebuild (no flicker,
            # selection preserved).
            dialog._apply_fetched_subscriptions([deck])

            populate_spy.assert_not_called()
            assert dialog._selected_ah_did() == ah_did

    def test_auto_refresh_defers_while_fetch_in_flight(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            ah_did = install_ah_deck()
            anki_did = config.deck_config(ah_did).anki_id
            deck = DeckFactory.create(ah_did=ah_did, anki_did=anki_did)
            mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[deck])

            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()

            # Isolate the in-flight branching from the "child dialog open" guard (the
            # test harness leaves sibling modal dialogs around).
            mocker.patch("ankihub.gui.decks_dialog.QApplication.activeModalWidget", return_value=None)
            mocker.patch("ankihub.gui.decks_dialog.QApplication.activePopupWidget", return_value=None)

            auto_refresh_mock = mocker.patch.object(dialog, "_auto_refresh_decks_list")
            defer_mock = mocker.patch.object(dialog._refresh_debounce_timer, "start")

            # A fetch is already in flight -> defer (re-arm the timer), don't drop or fetch.
            dialog._subscriptions_fetch_in_flight = True
            dialog._on_refresh_debounce_timeout()
            auto_refresh_mock.assert_not_called()
            defer_mock.assert_called_once()

            # Nothing in flight -> fetch.
            dialog._subscriptions_fetch_in_flight = False
            dialog._on_refresh_debounce_timeout()
            auto_refresh_mock.assert_called_once()

    def test_auto_refresh_only_triggers_on_genuine_return(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            ah_did = install_ah_deck()
            anki_did = config.deck_config(ah_did).anki_id
            deck = DeckFactory.create(ah_did=ah_did, anki_did=anki_did)
            mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[deck])

            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()

            start_mock = mocker.patch.object(dialog._refresh_debounce_timer, "start")
            activation_event = QEvent(QEvent.Type.ActivationChange)

            # Activation without a prior deactivation (e.g. while first showing the
            # dialog) must not schedule a refresh.
            mocker.patch.object(dialog, "isActiveWindow", return_value=True)
            dialog.changeEvent(activation_event)
            start_mock.assert_not_called()

            # Losing then regaining activation is a genuine return -> schedule one.
            mocker.patch.object(dialog, "isActiveWindow", return_value=False)
            dialog.changeEvent(activation_event)
            mocker.patch.object(dialog, "isActiveWindow", return_value=True)
            dialog.changeEvent(activation_event)
            start_mock.assert_called_once()

    def test_auto_refresh_discards_stale_async_result_after_sync_refresh(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
    ):
        """If a sync refresh runs while an async auto-refresh is in flight, the
        stale async result must be dropped on completion (generation guard) so it
        can't clobber the newer list.
        """
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            deck_name = "Existing Deck"
            ah_did = install_ah_deck(ah_deck_name=deck_name)
            anki_did = config.deck_config(ah_did).anki_id
            existing_deck = DeckFactory.create(ah_did=ah_did, anki_did=anki_did, name=deck_name)

            get_subs_mock = mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[existing_deck])

            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()
            assert dialog.decks_list.count() == 1

            # Capture the async on_success without firing it, so we control when (and
            # against which generation) the stale result lands.
            captured: dict = {}

            class FakeQueryOp:
                def __init__(self, *, op, success, parent):
                    captured["success"] = success

                def failure(self, failure):
                    return self

                def run_in_background(self):
                    pass  # never actually runs the op

            mocker.patch("ankihub.gui.decks_dialog.AddonQueryOp", FakeQueryOp)

            # Start the async auto-refresh: its on_success closure captures the
            # current generation. The op never runs (FakeQueryOp), so the in-flight
            # result is effectively pending.
            dialog._auto_refresh_decks_list()
            assert "success" in captured

            # A sync refresh (e.g. an unsubscribe) lands while the async is in flight,
            # rebuilds the list to a new state, and bumps the fetch generation.
            get_subs_mock.return_value = []
            dialog._refresh_decks_list()
            assert dialog.decks_list.count() == 0

            # Now fire the in-flight async's on_success with the stale list (still
            # containing the deck). The captured generation no longer matches, so the
            # result must be discarded — apply must not run, list must stay empty.
            apply_spy = mocker.spy(dialog, "_apply_fetched_subscriptions")
            captured["success"]([existing_deck])

            apply_spy.assert_not_called()
            assert dialog.decks_list.count() == 0

    def test_auto_refresh_modal_and_popup_guard(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
    ):
        """The debounce timeout must skip when a child modal/popup is open, but the
        dialog itself being application-modal must NOT block its own refresh — the
        `is not self` carve-out is what keeps auto-refresh working at all.
        """
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            ah_did = install_ah_deck()
            anki_did = config.deck_config(ah_did).anki_id
            deck = DeckFactory.create(ah_did=ah_did, anki_did=anki_did)
            mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[deck])

            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()

            active_modal_mock = mocker.patch(
                "ankihub.gui.decks_dialog.QApplication.activeModalWidget", return_value=None
            )
            active_popup_mock = mocker.patch(
                "ankihub.gui.decks_dialog.QApplication.activePopupWidget", return_value=None
            )
            auto_refresh_mock = mocker.patch.object(dialog, "_auto_refresh_decks_list")
            timer_start_mock = mocker.patch.object(dialog._refresh_debounce_timer, "start")

            # (a) A child modal dialog is open -> skip; closing it would re-trigger via
            # ActivationChange, so nothing is lost (no fetch, no re-arm here).
            active_modal_mock.return_value = QDialog(dialog)
            active_popup_mock.return_value = None
            auto_refresh_mock.reset_mock()
            timer_start_mock.reset_mock()
            dialog._on_refresh_debounce_timeout()
            auto_refresh_mock.assert_not_called()
            timer_start_mock.assert_not_called()

            # (b) The dialog itself is the active modal (it's application-modal) -> the
            # `is not self` carve-out lets the refresh proceed.
            active_modal_mock.return_value = dialog
            active_popup_mock.return_value = None
            auto_refresh_mock.reset_mock()
            dialog._subscriptions_fetch_in_flight = False
            dialog._on_refresh_debounce_timeout()
            auto_refresh_mock.assert_called_once()

            # (c) A popup (e.g. combo dropdown) is open -> skip (no fetch, no re-arm).
            active_modal_mock.return_value = None
            active_popup_mock.return_value = QWidget()
            auto_refresh_mock.reset_mock()
            timer_start_mock.reset_mock()
            dialog._on_refresh_debounce_timeout()
            auto_refresh_mock.assert_not_called()
            timer_start_mock.assert_not_called()

    def test_toggle_subdecks(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            # Install a deck with subdeck tags
            subdeck_name, anki_did, ah_did = self._install_deck_with_subdeck_tag(install_ah_deck, import_ah_note)
            # ... The subdeck should not exist yet
            assert aqt.mw.col.decks.by_name(subdeck_name) is None

            # Mock get_deck_subscriptions to return the deck
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_subscriptions",
                return_value=[DeckFactory.create(ah_did=ah_did, anki_did=anki_did)],
            )

            # Open the dialog
            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()
            qtbot.wait(200)

            # Select the deck and click the toggle subdeck button
            assert dialog.decks_list.count() == 1
            dialog.decks_list.setCurrentRow(0)
            qtbot.wait(200)

            assert dialog.subdecks_cb.isEnabled()
            dialog.subdecks_cb.click()
            qtbot.wait(200)

            # The subdeck should now exist
            assert aqt.mw.col.decks.by_name(subdeck_name) is not None

            # Click the toggle subdeck button again
            dialog.subdecks_cb.click()
            qtbot.wait(200)

            # The subdeck should not exist anymore
            assert aqt.mw.col.decks.by_name(subdeck_name) is None

    def _install_deck_with_subdeck_tag(
        self,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        anki_did: int = None,
    ) -> Tuple[str, DeckId, uuid.UUID]:
        """Install a deck with a subdeck tag and return the full subdeck name."""
        ah_did = install_ah_deck(anki_did=DeckId(anki_did))
        subdeck_name = "Subdeck"
        deck_name = config.deck_config(ah_did).name
        deck_name_as_tag = deck_name.replace(" ", "_")
        note_info = NoteInfoFactory.create(
            tags=[f"{SUBDECK_TAG}::{deck_name_as_tag}::{subdeck_name}"],
        )
        anki_did = config.deck_config(ah_did).anki_id
        import_ah_note(ah_did=ah_did, note_data=note_info, anki_did=anki_did)
        subdeck_full_name = f"{deck_name}::{subdeck_name}"
        return subdeck_full_name, anki_did, ah_did

    def test_change_destination_for_new_cards(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
        mock_study_deck_dialog_with_cb: MockStudyDeckDialogWithCB,
    ):
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            ah_did = install_ah_deck()

            # Mock get_deck_subscriptions to return the deck
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_subscriptions",
                return_value=[DeckFactory.create(ah_did=ah_did, anki_did=config.deck_config(ah_did).anki_id)],
            )

            # Mock the dialog that asks the user for the destination deck to choose
            # a new deck.
            new_destination_deck_name = "New Deck"
            install_ah_deck(anki_deck_name=new_destination_deck_name)
            new_home_deck_anki_id = aqt.mw.col.decks.id_for_name(new_destination_deck_name)
            mock_study_deck_dialog_with_cb(
                "ankihub.gui.decks_dialog.SearchableSelectionDialog",
                deck_name=new_destination_deck_name,
            )

            # Mock ask_user to not confirm moving cards
            mocker.patch("ankihub.gui.decks_dialog.ask_user", return_value=False)

            # Open the dialog and selec the deck
            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()
            dialog.decks_list.setCurrentRow(0)

            # Click the Set Updates Destination button
            dialog.set_new_cards_destination_btn.click()
            qtbot.wait(200)

            # Assert that the destination deck was updated
            assert config.deck_config(ah_did).anki_id == new_home_deck_anki_id

    @pytest.mark.parametrize(
        "user_accepts_move,subdecks_enabled,has_cards,same_destination",
        [
            # User accepts move scenarios
            (True, False, True, False),  # Basic accept move, no subdecks
            (True, True, True, False),  # Accept move with subdecks enabled
            # User declines move scenarios
            (False, False, True, False),  # Decline move
            # No dialog scenarios
            (None, False, False, False),  # No cards exist
            (None, False, True, True),  # Same destination selected
        ],
    )
    def test_move_cards_when_changing_destination(
        self,
        user_accepts_move,
        subdecks_enabled,
        has_cards,
        same_destination,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
        mock_study_deck_dialog_with_cb: MockStudyDeckDialogWithCB,
        next_deterministic_id: Callable[[], int],
    ):
        """Test card moving behavior when changing destination deck."""
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            # Setup test scenario (decks, cards, destinations)
            (
                ah_did,
                original_anki_did,
                new_anki_did,
                original_deck_name,
                destination_deck_name,
                expected_note_count,
            ) = self._setup_move_cards_test_scenario(
                has_cards,
                subdecks_enabled,
                same_destination,
                install_ah_deck,
                import_ah_note,
                next_deterministic_id,
            )

            # Setup all mocks
            (
                mock_ask_user,
                mock_subdeck_operation,
            ) = self._setup_move_cards_test_mocks(
                mocker,
                user_accepts_move,
                destination_deck_name,
                ah_did,
                original_anki_did,
                original_deck_name,
                mock_study_deck_dialog_with_cb,
            )

            # Open dialog and select deck
            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()
            dialog.decks_list.setCurrentRow(0)

            # Count cards before action
            if not same_destination:
                new_deck_card_count_before = aqt.mw.col.decks.card_count(new_anki_did, include_subdecks=True)

            # Click the change destination button
            dialog.set_new_cards_destination_btn.click()

            # Verify the destination was updated
            assert config.deck_config(ah_did).anki_id == new_anki_did

            # Verify dialog and card movement behavior
            should_show_dialog = user_accepts_move is not None
            should_move_cards = user_accepts_move and not same_destination
            should_call_subdeck_op = should_move_cards and subdecks_enabled

            if should_show_dialog:
                mock_ask_user.assert_called_once()
                if should_move_cards:
                    qtbot.wait(500)
                    original_count = aqt.mw.col.decks.card_count(original_anki_did, include_subdecks=True)
                    new_count = aqt.mw.col.decks.card_count(new_anki_did, include_subdecks=True)
                    expected_original = 0
                    expected_new = new_deck_card_count_before + expected_note_count
                    assert original_count == expected_original
                    assert new_count == expected_new
            else:
                mock_ask_user.assert_not_called()

            if should_call_subdeck_op:
                mock_subdeck_operation.assert_called_once()
                call_args = mock_subdeck_operation.call_args
                assert call_args[1]["ankihub_did"] == ah_did
                assert isinstance(call_args[1]["nids"], list)
                assert len(call_args[1]["nids"]) == expected_note_count
            else:
                mock_subdeck_operation.assert_not_called()

    def _setup_move_cards_test_scenario(
        self,
        has_cards: bool,
        subdecks_enabled: bool,
        same_destination: bool,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        next_deterministic_id: Callable[[], int],
    ) -> tuple[uuid.UUID, DeckId, DeckId, str, str, int]:
        """Setup deck scenario for move cards test."""
        original_anki_did = DeckId(next_deterministic_id())

        if has_cards and subdecks_enabled:
            # Use deck with subdeck tags for subdeck scenarios
            _, original_anki_did, ah_did = self._install_deck_with_subdeck_tag(
                install_ah_deck, import_ah_note, anki_did=original_anki_did
            )
            config.set_subdecks(ah_did, True)
            expected_note_count = 2  # 1 from subdeck tag + 1 from install_ah_deck
        elif has_cards:
            # Regular deck with cards
            ah_did = install_ah_deck(anki_did=original_anki_did)
            expected_note_count = 1
        else:
            ah_did = install_ah_deck(anki_did=original_anki_did)
            # Remove note to create empty deck
            nids = aqt.mw.col.find_notes("")
            aqt.mw.col.remove_notes(nids)
            expected_note_count = 0

        # Determine destination deck
        original_deck_name = config.deck_config(ah_did).name
        if same_destination:
            destination_deck_name = original_deck_name
            new_anki_did = original_anki_did
        else:
            destination_deck_name = "New Destination Deck"
            install_ah_deck(anki_deck_name=destination_deck_name)
            new_anki_did = aqt.mw.col.decks.id_for_name(destination_deck_name)

        return (
            ah_did,
            original_anki_did,
            new_anki_did,
            original_deck_name,
            destination_deck_name,
            expected_note_count,
        )

    def _setup_move_cards_test_mocks(
        self,
        mocker: MockerFixture,
        user_accepts_move: Optional[bool],
        destination_deck_name: str,
        ah_did: uuid.UUID,
        original_anki_did: DeckId,
        original_deck_name: str,
        mock_study_deck_dialog_with_cb: MockStudyDeckDialogWithCB,
    ) -> tuple[Mock, Mock]:
        """Setup all mocks for move cards test."""
        # Mock destination selection dialog
        mock_study_deck_dialog_with_cb(
            "ankihub.gui.decks_dialog.SearchableSelectionDialog",
            deck_name=destination_deck_name,
        )

        # Mock user response to move dialog
        mock_ask_user = mocker.patch("ankihub.gui.decks_dialog.ask_user")
        if user_accepts_move is not None:
            mock_ask_user.return_value = user_accepts_move

        # Mock subdeck operation
        mock_subdeck_operation = mocker.spy(decks_dialog, "build_subdecks_and_move_cards_to_them_in_background")

        # Mock get_deck_subscriptions
        mocker.patch.object(
            AnkiHubClient,
            "get_deck_subscriptions",
            return_value=[
                DeckFactory.create(
                    ah_did=ah_did,
                    anki_did=original_anki_did,
                    name=original_deck_name,
                )
            ],
        )

        return (
            mock_ask_user,
            mock_subdeck_operation,
        )

    def test_with_deck_not_installed(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        next_deterministic_id: Callable[[], int],
    ):
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            ah_did = next_deterministic_uuid()
            anki_did = next_deterministic_id()
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_subscriptions",
                return_value=[DeckFactory.create(ah_did=ah_did, anki_did=anki_did)],
            )

            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()

            assert dialog.decks_list.count() == 1

            # Select the deck from the list
            dialog.decks_list.setCurrentRow(0)
            qtbot.wait(200)

            assert hasattr(dialog, "deck_not_installed_label")

    @pytest.mark.parametrize("has_media", [True, False])
    def test_publish_note_type_media_upload(
        self,
        has_media: bool,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        mocker: MockerFixture,
        requests_mock: Mocker,
        mock_study_deck_dialog_with_cb: MockStudyDeckDialogWithCB,
    ):
        """Test media upload when publishing a new note type."""
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            # Setup deck as owner
            ah_did = install_ah_deck()
            config.deck_config(ah_did).user_relation = UserDeckRelation.OWNER

            # Create note type with optional media
            note_type = copy.deepcopy(aqt.mw.col.models.by_name("Basic"))
            note_type["name"] = "Test Note Type"
            note_type["id"] = 0
            note_type["tmpls"][0]["qfmt"] = '<img src="_test.jpg">{{Front}}' if has_media else "{{Front}}"

            new_mid = NotetypeId(aqt.mw.col.models.add_dict(note_type).id)
            note_type = aqt.mw.col.models.get(new_mid)

            # Setup mocks
            anki_did = config.deck_config(ah_did).anki_id
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_subscriptions",
                return_value=[DeckFactory.create(ah_did=ah_did, anki_did=anki_did)],
            )
            mock_study_deck_dialog_with_cb(
                "ankihub.gui.decks_dialog.SearchableSelectionDialog",
                deck_name=note_type["name"],
            )
            mocker.patch("ankihub.gui.decks_dialog.ask_user", return_value=True)

            expected_data = note_type.copy()
            expected_data["name"] = f"{note_type['name']} (Testdeck / user1)"
            requests_mock.post(
                f"{config.api_url}/decks/{ah_did}/create-note-type/",
                json=_to_ankihub_note_type(expected_data),
            )
            mock_media_upload = mocker.patch("ankihub.gui.decks_dialog.media_sync.start_media_upload")

            # Trigger publish
            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()
            dialog.decks_list.setCurrentRow(0)
            qtbot.wait(200)
            dialog.add_note_type_btn.click()
            qtbot.wait(200)

            # Verify media upload
            if has_media:
                mock_media_upload.assert_called_once_with({"_test.jpg"}, ah_did)
            else:
                mock_media_upload.assert_not_called()

    @pytest.mark.parametrize("has_media", [True, False])
    def test_update_templates_media_upload(
        self,
        has_media: bool,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note_type: ImportAHNoteType,
        ankihub_basic_note_type: NotetypeDict,
        qtbot: QtBot,
        mocker: MockerFixture,
        requests_mock: Mocker,
        mock_study_deck_dialog_with_cb: MockStudyDeckDialogWithCB,
    ):
        """Test media upload when publishing template/style updates."""
        with anki_session_with_addon_data.profile_loaded():
            self._mock_dependencies(mocker)

            # Setup deck as owner with existing note type
            ah_did = install_ah_deck()
            config.deck_config(ah_did).user_relation = UserDeckRelation.OWNER
            anki_did = config.deck_config(ah_did).anki_id

            # Import note type to AnkiHub DB
            import_ah_note_type(ah_did=ah_did, note_type=ankihub_basic_note_type)
            note_type = ankihub_basic_note_type

            # Modify note type with optional media
            note_type["tmpls"][0]["qfmt"] = '<img src="_updated.jpg">{{Front}}' if has_media else "{{Front}}"
            aqt.mw.col.models.update_dict(note_type)

            # Setup mocks
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_subscriptions",
                return_value=[DeckFactory.create(ah_did=ah_did, anki_did=anki_did)],
            )
            mock_study_deck_dialog_with_cb(
                "ankihub.gui.decks_dialog.SearchableSelectionDialog",
                deck_name=note_type["name"],
            )
            mocker.patch("ankihub.gui.decks_dialog.ask_user", return_value=True)

            requests_mock.patch(
                f"{config.api_url}/decks/{ah_did}/note-types/{note_type['id']}/",
                json=_to_ankihub_note_type(note_type),
            )
            mock_media_upload = mocker.patch("ankihub.gui.decks_dialog.media_sync.start_media_upload")

            # Trigger update
            dialog = DeckManagementDialog()
            dialog.display_subscribe_window()
            dialog.decks_list.setCurrentRow(0)
            qtbot.wait(200)
            dialog.update_templates_btn.click()
            qtbot.wait(200)

            # Verify media upload
            if has_media:
                mock_media_upload.assert_called_once_with({"_updated.jpg"}, ah_did)
            else:
                mock_media_upload.assert_not_called()

    def _mock_dependencies(self, mocker: MockerFixture) -> None:
        # Mock the config to return that the user is logged in
        mocker.patch.object(config, "is_logged_in", return_value=True)

        # Mock the ask_user function to always return True
        mocker.patch("ankihub.gui.operations.subdecks.ask_user", return_value=True)


def _setup_protected_deck_hierarchy(
    install_ah_deck: InstallAHDeck,
    deck_type: str,
    root_deck_name: str = "Testdeck",
) -> tuple[uuid.UUID, str, str, Optional[str]]:
    """Helper to create protected deck hierarchy for testing.

    Args:
        install_ah_deck: Fixture to install AnkiHub deck
        deck_type: "exam" or "filtered"
        root_deck_name: Name of the root deck (default: "Testdeck")

    Returns:
        Tuple of (ah_did, parent_name, core_name, child_name)
        Note: child_name will be None for filtered decks (they can't have children)
    """
    # Install root deck
    ah_did = install_ah_deck(anki_deck_name=root_deck_name)

    # Generate deck names
    parent_name = f"{root_deck_name}::Parent"
    core_name = f"{parent_name}::Protected"
    child_name = f"{core_name}::Child" if deck_type != "filtered" else None

    if deck_type == "exam":
        # Create all as normal decks (creating child creates parent chain)
        create_anki_deck(child_name)

        # Register core deck as exam subdeck
        core_id = aqt.mw.col.decks.id_for_name(core_name)
        config.upsert_block_exam_subdeck(
            core_id, due_date="2024-12-31", origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
        )
    elif deck_type == "filtered":
        # Create parent as normal deck
        create_anki_deck(parent_name)

        # Create core as filtered deck
        aqt.mw.col.decks.new_filtered(core_name)
    else:
        raise ValueError(f"Invalid deck_type: {deck_type}")

    return ah_did, parent_name, core_name, child_name


class TestBuildSubdecksAndMoveCardsToThem:
    @pytest.mark.parametrize(
        # The tag comparison is case-insensitive
        "use_lower_case_subdeck_tags",
        [True, False],
    )
    def test_basic(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        use_lower_case_subdeck_tags: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            _, ah_did = install_sample_ah_deck()

            # add subdeck tags to notes
            nids = mw.col.find_notes("deck:Testdeck")
            note1 = mw.col.get_note(nids[0])
            subdeck_tag_prefix = SUBDECK_TAG.lower() if use_lower_case_subdeck_tags else SUBDECK_TAG
            note1.tags = [f"{subdeck_tag_prefix}::Testdeck"]
            note1.flush()

            note2 = mw.col.get_note(nids[1])
            note2.tags = [f"{subdeck_tag_prefix}::Testdeck::B::C"]
            note2.flush()

            # call the function that moves all cards in the deck to their subdecks
            build_subdecks_and_move_cards_to_them(ah_did)

            # assert that the decks were created and the cards of the notes were moved to them
            assert note1.cards()
            for card in note1.cards():
                assert mw.col.decks.name(card.did) == "Testdeck"

            assert note2.cards()
            for card in note2.cards():
                assert mw.col.decks.name(card.did) == "Testdeck::B::C"

    def test_empty_normal_decks_get_deleted(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
    ):
        """Test that empty normal decks get deleted when build_subdecks_and_move_cards_to_them is called."""
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw
            # Install sample AH deck and get its deck ID
            _, ah_did = install_sample_ah_deck()

            # Create empty deck hierarchies
            parent_deck_name = "Testdeck::empty"
            empty_deck_name = f"{parent_deck_name}::A"

            # Create the decks
            mw.col.decks.add_normal_deck_with_name(empty_deck_name)

            # Verify the empty decks were created
            assert mw.col.decks.id_for_name(parent_deck_name)
            assert mw.col.decks.id_for_name(empty_deck_name)

            # Call the function that reorganizes decks
            build_subdecks_and_move_cards_to_them(ah_did)

            # Assert empty normal decks were deleted
            assert mw.col.decks.id_for_name(parent_deck_name) is None
            assert mw.col.decks.id_for_name(empty_deck_name) is None

    def test_filtered_decks_and_ancestors_and_descendants_are_protected(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
    ):
        """Test that filtered decks and their ancestors and descendants are protected from deletion."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did, parent_name, core_name, child_name = _setup_protected_deck_hierarchy(install_ah_deck, "filtered")

            # Call the function
            build_subdecks_and_move_cards_to_them(ah_did)

            # Assert ancestor and core are protected from deletion
            assert aqt.mw.col.decks.id_for_name(parent_name) is not None, "Ancestor deck should be protected"
            assert aqt.mw.col.decks.id_for_name(core_name) is not None, "Core protected deck should exist"

            # Verify core deck is still configured correctly
            core_id = aqt.mw.col.decks.id_for_name(core_name)
            assert aqt.mw.col.decks.is_filtered(core_id)

    def test_empty_exam_subdecks_are_removed(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
    ):
        """Test that empty exam subdecks are removed during build_subdecks_and_move_cards_to_them."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did, parent_name, core_name, child_name = _setup_protected_deck_hierarchy(install_ah_deck, "exam")

            # Call the function
            build_subdecks_and_move_cards_to_them(ah_did)

            # Empty exam subdecks should be removed
            assert aqt.mw.col.decks.id_for_name(core_name) is None, "Empty exam subdeck should be removed"
            assert aqt.mw.col.decks.id_for_name(child_name) is None, "Empty exam subdeck descendant should be removed"
            # Parent should also be removed since it's empty
            assert aqt.mw.col.decks.id_for_name(parent_name) is None, "Empty parent should be removed"

    def test_notes_not_moved_out_of_block_exam_subdecks(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
    ):
        """Test that notes in block exam subdecks are not moved even if they have subdeck tags."""
        with anki_session_with_addon_data.profile_loaded():
            # Create deck and install it as an AnkiHub deck
            anki_did = DeckId(1)
            ah_did = install_ah_deck(anki_did=anki_did, anki_deck_name="Testdeck")

            # Create a block exam subdeck
            exam_subdeck_name = "Testdeck::ExamSubdeck"
            exam_subdeck_id = create_anki_deck(exam_subdeck_name)
            config.upsert_block_exam_subdeck(
                exam_subdeck_id, due_date="2024-12-31", origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
            )

            # Create a note with subdeck tags directly in the exam subdeck
            note_info = NoteInfoFactory.create(tags=[f"{SUBDECK_TAG}::Testdeck::B"])
            import_ah_note(ah_did=ah_did, anki_did=exam_subdeck_id, note_data=note_info)
            note = aqt.mw.col.get_note(NoteId(note_info.anki_nid))

            assert note.cards()[0].did == exam_subdeck_id, "Note should be in the exam subdeck"

            # Call the function
            build_subdecks_and_move_cards_to_them(ah_did)

            # Assert that the note is still in the exam subdeck (not moved to the subdeck from the tag)
            note.load()
            assert aqt.mw.col.decks.name(note.cards()[0].did) == exam_subdeck_name, "Note should remain in exam subdeck"

    def test_notes_not_moved_out_filtered_decks(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            # Set the config to not suspend new cards of new notes.
            # This is needed because the filtered deck will be empty otherwise.
            config.public_config["suspend_new_cards_of_new_notes"] = "never"

            _, ah_did = install_sample_ah_deck()

            nids = mw.col.find_notes("deck:Testdeck")

            # create a filtered deck that will contain the cards of the imported deck
            filtered_deck = mw.col.sched.get_or_create_filtered_deck(DeckId(0))
            filtered_deck.name = "filtered deck"
            filtered_deck.config.search_terms.pop(0)
            filtered_deck.config.search_terms.append(
                FilteredDeckConfig.SearchTerm(
                    search="deck:Testdeck",
                    limit=100,
                )
            )
            mw.col.sched.add_or_update_filtered_deck(filtered_deck)
            filtered_deck_id = mw.col.decks.id("filtered deck", create=False)
            filtered_deck = mw.col.sched.get_or_create_filtered_deck(filtered_deck_id)

            # assign a subdeck tag to a note
            nids = mw.col.find_notes("deck:Testdeck")
            note = mw.col.get_note(nids[0])
            note.tags = [f"{SUBDECK_TAG}::Testdeck::B::C"]
            note.flush()

            # assert that the note is in the filtered deck to be safe
            assert note.cards()
            for card in note.cards():
                assert card.did == filtered_deck.id

            # call the function that moves all cards in the deck to their subdecks
            build_subdecks_and_move_cards_to_them(ah_did)

            # assert that only the odid of the cards of the note was changed
            assert note.cards()
            for card in note.cards():
                assert mw.col.decks.name(card.did) == "filtered deck"
                assert mw.col.decks.name(card.odid) == "Testdeck::B::C"

    def test_note_without_subdeck_tag_not_moved(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            _, ah_did = install_sample_ah_deck()

            # move cards of a note to the default deck
            nids = mw.col.find_notes("deck:Testdeck")
            note = mw.col.get_note(nids[0])
            mw.col.set_deck(note.card_ids(), 1)

            # call the function that moves all cards in the deck to their subdecks
            build_subdecks_and_move_cards_to_them(ah_did)

            # assert that the cards of the note were not moved because the note has no subdeck tag
            assert note.cards()
            for card in note.cards():
                assert card.did == 1


def test_create_copy_browser_action_does_not_copy_ah_nid(
    anki_session_with_addon_data: AnkiSession,
    ankihub_basic_note_type: Dict[str, Any],
    next_deterministic_uuid: Callable[[], uuid.UUID],
    qtbot: QtBot,
):
    # Run the entry point so that the changes to the create copy action are applied.
    entry_point.run()
    with anki_session_with_addon_data.profile_loaded():
        mw = anki_session_with_addon_data.mw

        # Create a note.
        note = mw.col.new_note(ankihub_basic_note_type)
        note["Front"] = "front"
        note["Back"] = "back"
        note[ANKIHUB_NOTE_TYPE_FIELD_NAME] = str(next_deterministic_uuid())
        mw.col.add_note(note, DeckId(1))

        # Use the browser context menu action to create a copy of the note.
        browser = Browser(mw)
        qtbot.addWidget(browser)
        browser.show()
        # ... Select the note.
        browser.form.tableView.selectRow(0)
        # ... And call the action.
        browser.on_create_copy()

        # Check that the ANKIHUB_NOTE_TYPE_FIELD_NAME field is empty.
        add_cards_dialog: AddCards = aqt.dialogs._dialogs["AddCards"][1]
        note = add_cards_dialog.editor.note
        assert note.fields == ["front", "back", ""]


class TestFlattenDeck:
    def test_cards_get_moved_to_root_deck_and_subdecks_are_deleted(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            _, ah_did = install_sample_ah_deck()

            # add subdeck
            subdeck_name = "Testdeck::A::B"
            mw.col.decks.add_normal_deck_with_name(subdeck_name)
            subdeck_id = mw.col.decks.id_for_name(subdeck_name)

            # move cards of a note to the subdeck
            nids = mw.col.find_notes("deck:Testdeck")
            note = mw.col.get_note(nids[0])
            mw.col.set_deck(note.card_ids(), subdeck_id)

            # call the function that flattens the deck and removes all subdecks
            flatten_deck(ah_did)

            # assert that the cards of the note were moved back to the root deck
            assert note.cards()
            for card in note.cards():
                assert mw.col.decks.name(card.did) == "Testdeck"

            # assert that the subdecks were deleted
            assert mw.col.decks.by_name(subdeck_name) is None

    @pytest.mark.parametrize("deck_type", ["exam", "filtered"])
    def test_protected_decks_and_ancestors_and_descendants_are_protected(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        deck_type: str,
    ):
        """Test that protected decks (exam/filtered) and their ancestors and descendants are protected from deletion."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did, parent_name, core_name, child_name = _setup_protected_deck_hierarchy(install_ah_deck, deck_type)

            # Call the function
            flatten_deck(ah_did)

            # Assert ancestor and core are protected from deletion
            assert aqt.mw.col.decks.id_for_name(parent_name) is not None, (
                f"Ancestor deck should be protected ({deck_type})"
            )
            assert aqt.mw.col.decks.id_for_name(core_name) is not None, (
                f"Core protected deck should exist ({deck_type})"
            )

            # If child deck was set up, check if it was protected
            if child_name:
                assert aqt.mw.col.decks.id_for_name(child_name) is not None, (
                    f"Descendant deck should be protected ({deck_type})"
                )

            # Verify core deck is still configured correctly
            core_id = aqt.mw.col.decks.id_for_name(core_name)
            if deck_type == "exam":
                exam_configs = config.get_block_exam_subdecks()
                assert any(int(cfg.subdeck_id) == core_id for cfg in exam_configs)
            elif deck_type == "filtered":
                assert aqt.mw.col.decks.is_filtered(core_id)


def test_reset_local_changes_to_notes(
    anki_session_with_addon_data: AnkiSession,
    install_sample_ah_deck: InstallSampleAHDeck,
    mock_client_get_note_type: MockClientGetNoteType,
    mocker: MockerFixture,
):
    """User-initiated Reset (strip=False): personal tags and globally protected fields survive."""
    with anki_session_with_addon_data.profile_loaded():
        mw = anki_session_with_addon_data.mw

        _, ah_did = install_sample_ah_deck()

        # ids of notes are from small_ankihub.txt
        basic_note_1 = mw.col.get_note(NoteId(1608240029527))
        basic_note_2 = mw.col.get_note(NoteId(1608240057545))

        # Edit Front + Back and move the note. Front is personally protected (auto-protect).
        # Back is only globally protected — no personal tag — so a surviving edit proves
        # the importer honours protected_fields, not AnkiHub_Protect::Back.
        basic_note_1["Front"] = "changed front"
        basic_note_1["Back"] = "changed back"
        basic_note_1.tags = [f"{TAG_FOR_PROTECTING_FIELDS}::Front"]
        basic_note_1.flush()
        mw.col.set_deck(basic_note_1.card_ids(), 1)

        # delete a note
        mw.col.remove_notes([basic_note_2.id])

        # mock the client functions that are called to get the data needed for resetting local changes
        mocker.patch.object(AnkiHubClient, "get_protected_fields", return_value={basic_note_1.mid: ["Back"]})
        mocker.patch.object(AnkiHubClient, "get_protected_tags")
        mock_client_get_note_type([note_type for note_type in mw.col.models.all()])

        nids = ankihub_db.anki_nids_for_ankihub_deck(ah_did)
        reset_local_changes_to_notes(nids=nids, ah_did=ah_did, strip_personal_protect_tags=False)

        # Front: personally protected → edit and protect tag survive (NRT-897).
        # Back: globally protected, no personal tag → field stays edited.
        # Note is still in the deck it was moved to (Reset shouldn't move cards between decks).
        basic_note_1.load()
        assert basic_note_1["Front"] == "changed front"
        assert basic_note_1["Back"] == "changed back"
        assert f"{TAG_FOR_PROTECTING_FIELDS}::Front" in basic_note_1.tags
        assert f"{TAG_FOR_PROTECTING_FIELDS}::Back" not in basic_note_1.tags
        assert basic_note_1.cards()
        for card in basic_note_1.cards():
            assert card.did == 1

        # assert that basic_note_2 was added back and is in the ankihub deck
        basic_note_2.load()
        assert basic_note_2["Front"] == "<p>This is the front 2 without review</p>"
        assert basic_note_2.cards()
        for card in basic_note_2.cards():
            assert mw.col.decks.name(card.did) == "Testdeck"


def test_reset_local_changes_to_notes_strips_personal_protect_tags(
    anki_session_with_addon_data: AnkiSession,
    install_sample_ah_deck: InstallSampleAHDeck,
    mock_client_get_note_type: MockClientGetNoteType,
    mocker: MockerFixture,
):
    """True still strips personal protect tags except those matching globally protected fields."""
    with anki_session_with_addon_data.profile_loaded():
        mw = anki_session_with_addon_data.mw

        _, ah_did = install_sample_ah_deck()

        basic_note_1 = mw.col.get_note(NoteId(1608240029527))
        basic_note_1["Front"] = "changed front"
        basic_note_1["Back"] = "changed back"
        basic_note_1.tags = [f"{TAG_FOR_PROTECTING_FIELDS}::Front", f"{TAG_FOR_PROTECTING_FIELDS}::Back"]
        basic_note_1.flush()

        mocker.patch.object(AnkiHubClient, "get_protected_fields", return_value={basic_note_1.mid: ["Back"]})
        mocker.patch.object(AnkiHubClient, "get_protected_tags")
        mock_client_get_note_type([note_type for note_type in mw.col.models.all()])

        reset_local_changes_to_notes(nids=[basic_note_1.id], ah_did=ah_did, strip_personal_protect_tags=True)

        basic_note_1.load()
        assert basic_note_1["Front"] == "This is the front 1"
        assert basic_note_1["Back"] == "changed back"
        assert f"{TAG_FOR_PROTECTING_FIELDS}::Front" not in basic_note_1.tags
        assert f"{TAG_FOR_PROTECTING_FIELDS}::Back" in basic_note_1.tags


def test_reset_local_changes_to_notes_keeps_personally_protected_fields(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
    mock_client_get_note_type: MockClientGetNoteType,
    mocker: MockerFixture,
):
    """Unprotected fields reset; personally protected fields are left alone even if not globally protected."""
    with anki_session_with_addon_data.profile_loaded():
        ah_did = install_ah_deck()
        note_info = import_ah_note(ah_did=ah_did)

        note = aqt.mw.col.get_note(ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid))
        note["Front"] = "changed front"
        note["Back"] = "personal content"
        note.tags = [f"{TAG_FOR_PROTECTING_FIELDS}::Back"]
        aqt.mw.col.update_note(note)

        mocker.patch.object(AnkiHubClient, "get_protected_fields", return_value={})
        mocker.patch.object(AnkiHubClient, "get_protected_tags", return_value=[])
        mock_client_get_note_type([note_type for note_type in aqt.mw.col.models.all()])

        reset_local_changes_to_notes(nids=[note.id], ah_did=ah_did, strip_personal_protect_tags=False)

        note.load()
        assert note["Back"] == "personal content"
        assert f"{TAG_FOR_PROTECTING_FIELDS}::Back" in note.tags
        assert note["Front"] == note_info.fields[0].value


def test_reset_local_changes_to_notes_keeps_fields_when_protect_all_tag(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
    mock_client_get_note_type: MockClientGetNoteType,
    mocker: MockerFixture,
):
    """AnkiHub_Protect::All (Protect Fields → all) blocks Reset of every field when strip=False."""
    with anki_session_with_addon_data.profile_loaded():
        ah_did = install_ah_deck()
        note_info = import_ah_note(ah_did=ah_did)

        note = aqt.mw.col.get_note(ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid))
        note["Front"] = "changed front"
        note["Back"] = "changed back"
        note.tags = [TAG_FOR_PROTECTING_ALL_FIELDS]
        aqt.mw.col.update_note(note)

        mocker.patch.object(AnkiHubClient, "get_protected_fields", return_value={})
        mocker.patch.object(AnkiHubClient, "get_protected_tags", return_value=[])
        mock_client_get_note_type([note_type for note_type in aqt.mw.col.models.all()])

        reset_local_changes_to_notes(nids=[note.id], ah_did=ah_did, strip_personal_protect_tags=False)

        note.load()
        assert note["Front"] == "changed front"
        assert note["Back"] == "changed back"
        assert TAG_FOR_PROTECTING_ALL_FIELDS in note.tags


def test_reset_local_changes_to_notes_strips_protect_all_tag(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
    mock_client_get_note_type: MockClientGetNoteType,
    mocker: MockerFixture,
):
    """True strips AnkiHub_Protect::All; it is never treated as a globally protected field tag."""
    with anki_session_with_addon_data.profile_loaded():
        ah_did = install_ah_deck()
        note_info = import_ah_note(ah_did=ah_did)

        note = aqt.mw.col.get_note(ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid))
        note["Front"] = "changed front"
        note["Back"] = "changed back"
        note.tags = [TAG_FOR_PROTECTING_ALL_FIELDS]
        aqt.mw.col.update_note(note)

        mocker.patch.object(AnkiHubClient, "get_protected_fields", return_value={})
        mocker.patch.object(AnkiHubClient, "get_protected_tags", return_value=[])
        mock_client_get_note_type([note_type for note_type in aqt.mw.col.models.all()])

        reset_local_changes_to_notes(nids=[note.id], ah_did=ah_did, strip_personal_protect_tags=True)

        note.load()
        assert note["Front"] == note_info.fields[0].value
        assert note["Back"] == note_info.fields[1].value
        assert TAG_FOR_PROTECTING_ALL_FIELDS not in note.tags


def test_db_check_resets_decks_without_stripping_personal_protect_tags(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    mocker: MockerFixture,
):
    """Pins the wiring the dialog's "Protected fields and tags will not be affected" promise
    depends on; the reset itself is covered by the test above."""
    with anki_session_with_addon_data.profile_loaded():
        ah_did = install_ah_deck()

        reset_mock = mocker.patch("ankihub.gui.operations.db_check.anki_db_check.reset_local_changes_to_notes")

        _reset_decks([ah_did])

        assert reset_mock.call_args.kwargs["strip_personal_protect_tags"] is False


def _run_taskman_with_progress(*args, **kwargs):
    task = kwargs.get("task") or args[0]
    kwargs["on_done"](future_with_result(task()))


def test_browser_reset_does_not_strip_personal_protect_tags(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
    mocker: MockerFixture,
):
    """Pins NRT-897: both browser Reset entry points pass strip_personal_protect_tags=False."""
    with anki_session_with_addon_data.profile_loaded():
        ah_did = install_ah_deck()
        note_info = import_ah_note(ah_did=ah_did)
        nid = ankihub_db.anki_nid_for_ankihub_nid(note_info.ah_nid)

        reset_mock = mocker.patch("ankihub.gui.browser.browser.reset_local_changes_to_notes")
        mocker.patch.object(aqt.mw.taskman, "with_progress", side_effect=_run_taskman_with_progress)
        mocker.patch("ankihub.gui.browser.browser.tooltip")
        mocker.patch("ankihub.gui.browser.browser.choose_ankihub_deck", return_value=ah_did)
        mocker.patch("ankihub.gui.browser.browser.ask_user", return_value=True)
        mocker.patch.object(aqt.mw, "reset")

        browser = mocker.Mock()
        _on_reset_local_changes_action(browser, [nid])
        assert reset_mock.call_args.kwargs["strip_personal_protect_tags"] is False

        reset_mock.reset_mock()
        _on_reset_deck_action(browser)
        assert reset_mock.call_args.kwargs["strip_personal_protect_tags"] is False


def test_migrate_profile_data_from_old_location(
    anki_session_with_addon_before_profile_support: AnkiSession,
    mocker: MockerFixture,
):
    anki_session = anki_session_with_addon_before_profile_support

    # mock update_decks_and_media so that the add-on doesn't try to download updates from AnkiHub
    mocker.patch("ankihub.gui.deck_updater.ah_deck_updater.update_decks_and_media")

    # run the entrypoint and load the profile to trigger the migration
    entry_point.run()
    with anki_session.profile_loaded():
        pass

    # Assert that the profile data was migrated
    assert {x.name for x in profile_files_path().glob("*") if not x.name.startswith("ankihub.db")} == {
        ".private_config.json"
    }
    assert config.user() == "user1"
    assert len(config.deck_ids()) == 1

    # Assert the expected contents of the ankihub base folder
    assert set([x.name for x in ankihub_base_path().glob("*")]) == {
        str(TEST_PROFILE_ID),
        "ankihub.log",
    }


def test_profile_swap(
    anki_session_with_addon_data: AnkiSession,
    mocker: MockerFixture,
    install_sample_ah_deck: InstallSampleAHDeck,
):
    anki_session = anki_session_with_addon_data

    # already exists
    PROFILE_1_NAME = "User 1"
    PROFILE_1_ID = TEST_PROFILE_ID
    # will be created in the test
    PROFILE_2_NAME = "User 2"
    PROFILE_2_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")

    general_setup_mock = mocker.patch("ankihub.entry_point._general_setup")

    entry_point.run()

    # load the first profile and import a deck
    with anki_session.profile_loaded():
        mw = anki_session.mw

        assert profile_files_path() == ankihub_base_path() / str(PROFILE_1_ID)

        install_sample_ah_deck()

        # the database should contain the imported deck
        assert len(ankihub_db.ankihub_dids()) == 1
        # the config should contain the deck subscription
        assert len(config.deck_ids()) == 1

    # create the second profile
    mw.pm.create(PROFILE_2_NAME)

    # load the second profile
    mw.pm.load(PROFILE_2_NAME)
    # monkey patch uuid4 so that the id of the second profile is known
    mocker.patch("uuid.uuid4", return_value=PROFILE_2_ID)
    with anki_session.profile_loaded():
        assert profile_files_path() == ankihub_base_path() / str(PROFILE_2_ID)
        # the database should be empty
        assert len(ankihub_db.ankihub_dids()) == 0
        # the config should not conatin any deck subscriptions
        assert len(config.deck_ids()) == 0

    # load the first profile again
    mw.pm.load(PROFILE_1_NAME)
    with anki_session.profile_loaded():
        assert profile_files_path() == ankihub_base_path() / str(PROFILE_1_ID)
        # the database should contain the imported deck
        assert len(ankihub_db.ankihub_dids()) == 1
        # the config should contain the deck subscription
        assert len(config.deck_ids()) == 1

    # assert that the general_setup function was only called once
    assert general_setup_mock.call_count == 1


def test_migrate_addon_data_from_old_location(
    anki_session_with_addon_data: AnkiSession,
):
    # Move the profile data to the old location and add a file to the folder
    old_profile_files_path = settings.user_files_path() / settings.get_anki_profile_id()
    shutil.move(settings.profile_files_path(), old_profile_files_path)
    (old_profile_files_path / "test").touch()

    assert not settings.profile_files_path().exists()  # sanity check

    # Start the add-on and load the profile to trigger the migration
    entry_point.run()
    with anki_session_with_addon_data.profile_loaded():
        pass

    # Assert that the profile data was migrated to the new location and the file was also moved
    assert not old_profile_files_path.exists()
    assert settings.profile_files_path().exists()
    assert (settings.profile_files_path() / "test").exists()


class TestDeckUpdater:
    def test_update_note(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
        mock_ankihub_sync_dependencies: None,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Install a deck to be updated
            ah_did = install_ah_deck()

            # Mock client.get_deck_updates to return a note update
            note_info = import_ah_note(ah_did=ah_did)
            note_info.fields[0].value = "changed"

            protected_fields = {note_info.mid: ["Back"]}
            latest_update = datetime.now()
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_updates",
                return_value=DeckUpdates(
                    latest_update=latest_update,
                    protected_fields=protected_fields,
                    protected_tags=[],
                    notes=[note_info],
                ),
            )

            mocker.patch.object(
                AnkiHubClient,
                "get_deck_by_id",
                return_value=DeckFactory.create(ah_did=ah_did),
            )

            mocker.patch.object(
                AnkiHubClient,
                "get_note_types_dict_for_deck",
                return_value={note_info.mid: aqt.mw.col.models.get(NotetypeId(note_info.mid))},
            )

            # Use the deck updater to update the deck
            ah_deck_updater.update_decks_and_media(
                ah_dids=[ah_did],
                start_media_sync=False,
                raise_if_full_sync_required=True,
            )

            # Assert last_update_results are accurate
            deck_updates_results = ah_deck_updater.last_deck_updates_results()
            assert len(deck_updates_results) == 1
            deck_update_result = deck_updates_results[0]
            assert deck_update_result.ankihub_did == ah_did
            assert deck_update_result.updated_nids == [note_info.anki_nid]
            assert deck_update_result.created_nids == []
            assert deck_update_result.skipped_nids == []

            # Assert that the note was updated in Anki
            note = aqt.mw.col.get_note(NoteId(note_info.anki_nid))
            assert note["Front"] == "changed"

            # Assert that the note was updated in the add-on database
            note_info = ankihub_db.note_data(note.id)
            assert note_info.fields[0].value == "changed"

            # Assert that the last update time was updated in the config
            assert config.deck_config(ah_did).latest_update == latest_update
            assert config.deck_config(ah_did).globally_protected_fields == protected_fields

    @pytest.mark.parametrize(
        "initial_tags, incoming_optional_tags, expected_tags",
        [
            # An optional tag gets added
            (
                ["foo::bar"],
                ["AnkiHub_Optional::tag_group::test1"],
                ["foo::bar", "AnkiHub_Optional::tag_group::test1"],
            ),
            # Optional tag of current deck gets removed
            (
                ["AnkiHub_Optional::tag_group::test1"],
                [],
                [],
            ),
            # Optional tag of other deck extension is not removed
            (
                ["AnkiHub_Optional::other_tag_group::test1"],
                [],
                ["AnkiHub_Optional::other_tag_group::test1"],
            ),
            # Optional tag gets replaced
            (
                ["foo::bar", "AnkiHub_Optional::tag_group::test1"],
                ["AnkiHub_Optional::tag_group::test2"],
                ["foo::bar", "AnkiHub_Optional::tag_group::test2"],
            ),
        ],
    )
    def test_update_optional_tags(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        initial_tags: List[str],
        incoming_optional_tags: List[str],
        expected_tags: List[str],
        mocker: MockerFixture,
        mock_ankihub_sync_dependencies: None,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            # Create note with initial tags
            note_info = import_ah_note(ah_did=ah_did)
            note = aqt.mw.col.get_note(NoteId(note_info.anki_nid))
            note.tags = initial_tags
            aqt.mw.col.update_note(note)

            # Mock client to return a deck extension update with incoming_optional_tags
            latest_update = datetime.now()

            mocker.patch.object(
                AnkiHubClient,
                "get_deck_by_id",
                return_value=DeckFactory.create(ah_did=ah_did),
            )

            deck_extension = DeckExtensionFactory.create(ah_did=ah_did, tag_group_name="tag_group")
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_extensions_by_deck_id",
                return_value=[deck_extension],
            )

            mocker.patch.object(
                AnkiHubClient,
                "get_deck_extension_updates",
                return_value=[
                    DeckExtensionUpdateChunk(
                        note_customizations=[
                            NoteCustomization(
                                ankihub_nid=note_info.ah_nid,
                                tags=incoming_optional_tags,
                            ),
                        ],
                        latest_update=latest_update,
                    ),
                ],
            )

            # Update the deck
            deck_updater = _AnkiHubDeckUpdater()
            deck_updater.update_decks_and_media(
                ah_dids=[ah_did],
                start_media_sync=False,
                raise_if_full_sync_required=True,
            )

            # Assert that the note now has the expected tags
            note.load()
            assert set(note.tags) == set(expected_tags)

            # Assert that the deck extension info was saved in the config
            assert config.deck_extension_config(extension_id=deck_extension.id) == DeckExtensionConfig(
                ah_did=ah_did,
                owner_id=deck_extension.owner_id,
                name=deck_extension.name,
                tag_group_name=deck_extension.tag_group_name,
                description=deck_extension.description,
                latest_update=latest_update,
            )

    def test_removes_deck_extension_config_when_no_longer_on_ankihub(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
        mock_ankihub_sync_dependencies: None,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            # The add-on still has a local config entry for the extension
            deck_extension = DeckExtensionFactory.create(ah_did=ah_did, tag_group_name="tag_group")
            config.create_or_update_deck_extension_config(deck_extension)
            assert config.deck_extension_config(extension_id=deck_extension.id) is not None

            mocker.patch.object(
                AnkiHubClient,
                "get_deck_by_id",
                return_value=DeckFactory.create(ah_did=ah_did),
            )
            # The extension is no longer returned by the server (unsubscribed or deleted)
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_extensions_by_deck_id",
                return_value=[],
            )

            deck_updater = _AnkiHubDeckUpdater()
            deck_updater.update_decks_and_media(
                ah_dids=[ah_did],
                start_media_sync=False,
                raise_if_full_sync_required=True,
            )

            # The orphaned config entry is removed
            assert config.deck_extension_config(extension_id=deck_extension.id) is None

    def test_removing_orphaned_deck_extension_config_is_scoped_to_the_synced_deck(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
        mock_ankihub_sync_dependencies: None,
    ):
        with anki_session_with_addon_data.profile_loaded():
            synced_ah_did = install_ah_deck()
            other_ah_did = install_ah_deck()

            # Local config entries for an extension on each deck
            synced_deck_extension = DeckExtensionFactory.create(ah_did=synced_ah_did, tag_group_name="tag_group_a")
            other_deck_extension = DeckExtensionFactory.create(ah_did=other_ah_did, tag_group_name="tag_group_b")
            config.create_or_update_deck_extension_config(synced_deck_extension)
            config.create_or_update_deck_extension_config(other_deck_extension)

            mocker.patch.object(
                AnkiHubClient,
                "get_deck_by_id",
                return_value=DeckFactory.create(ah_did=synced_ah_did),
            )
            # The synced deck no longer has its extension on the server
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_extensions_by_deck_id",
                return_value=[],
            )

            deck_updater = _AnkiHubDeckUpdater()
            deck_updater.update_decks_and_media(
                ah_dids=[synced_ah_did],
                start_media_sync=False,
                raise_if_full_sync_required=True,
            )

            # Only the synced deck's orphaned entry is removed; the other deck's entry is left intact
            assert config.deck_extension_config(extension_id=synced_deck_extension.id) is None
            assert config.deck_extension_config(extension_id=other_deck_extension.id) is not None

    @pytest.mark.parametrize(
        "current_relation, incoming_relation",
        [
            (UserDeckRelation.SUBSCRIBER, UserDeckRelation.MAINTAINER),
            (UserDeckRelation.MAINTAINER, UserDeckRelation.SUBSCRIBER),
            (UserDeckRelation.SUBSCRIBER, UserDeckRelation.SUBSCRIBER),
        ],
    )
    def test_user_relation_gets_updated_in_deck_config(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
        current_relation: UserDeckRelation,
        incoming_relation: UserDeckRelation,
        mock_ankihub_sync_dependencies: None,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Install deck and set the current relation in the config
            ah_did = install_ah_deck()
            deck = DeckFactory.create(
                ah_did=ah_did,
                user_relation=current_relation,
                has_note_embeddings=True,
            )
            config.update_deck(deck)

            # Mock client.get_deck_by_id to return the deck with the incoming relation
            deck = copy.deepcopy(deck)
            deck.user_relation = incoming_relation
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_by_id",
                return_value=deck,
            )

            # Update the deck
            deck_updater = _AnkiHubDeckUpdater()
            deck_updater.update_decks_and_media(
                ah_dids=[ah_did],
                start_media_sync=False,
                raise_if_full_sync_required=True,
            )

            # Assert that the deck config was updated with the incoming relation
            assert config.deck_config(ah_did).user_relation == incoming_relation
            assert config.deck_config(ah_did).has_note_embeddings is True


class TestSyncWithAnkiHub:
    """Tests for the sync_with_ankihub operation."""

    @pytest.mark.parametrize(
        "subscribed_to_deck",
        [True, False],
    )
    @pytest.mark.qt_no_exception_capture
    def test_sync_uninstalls_unsubscribed_decks(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        mocker: MockerFixture,
        mock_client_methods_called_during_ankihub_sync: None,
        sync_with_ankihub: SyncWithAnkiHub,
        subscribed_to_deck: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            # Install a deck
            anki_did, ah_did = install_sample_ah_deck()

            # Mock client methods
            deck = DeckFactory.create(ah_did=ah_did)
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_subscriptions",
                return_value=[deck] if subscribed_to_deck else [],
            )
            mocker.patch.object(AnkiHubClient, "get_deck_by_id", return_value=deck)

            # Set a fake token so that the sync is not skipped
            config.save_token("test_token")

            # Sync
            sync_with_ankihub()

            # Assert that the deck was uninstalled if the user is not subscribed to it,
            # else assert that it was not uninstalled
            assert config.deck_ids() == ([ah_did] if subscribed_to_deck else [])
            assert ankihub_db.ankihub_dids() == ([ah_did] if subscribed_to_deck else [])

            mids = [mw.col.get_note(nid).mid for nid in mw.col.find_notes(f"did:{anki_did}")]
            is_ankihub_note_type = [
                note_type_contains_field(mw.col.models.get(mid), ANKIHUB_NOTE_TYPE_FIELD_NAME) for mid in mids
            ]
            assert all(is_ankihub_note_type) if subscribed_to_deck else not any(is_ankihub_note_type)

    @pytest.mark.qt_no_exception_capture
    def test_sync_updates_api_version_on_last_sync(
        self,
        anki_session_with_addon_data: AnkiSession,
        sync_with_ankihub: SyncWithAnkiHub,
        mock_ankihub_sync_dependencies: None,
    ):
        assert config._private_config.api_version_on_last_sync is None  # sanity check

        with anki_session_with_addon_data.profile_loaded():
            sync_with_ankihub()

        assert config._private_config.api_version_on_last_sync == API_VERSION

    @pytest.mark.qt_no_exception_capture
    @pytest.mark.parametrize(
        "is_for_anking_deck",
        [True, False],
    )
    def test_sync_applies_pending_notes_actions(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
        mock_ankihub_sync_dependencies: None,
        sync_with_ankihub: SyncWithAnkiHub,
        qtbot: QtBot,
        is_for_anking_deck: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Setup deck with a note that has a suspended card
            ah_did = install_ah_deck(ah_did=config.anking_deck_id if is_for_anking_deck else None)
            note_info = import_ah_note(
                ah_did=ah_did,
            )
            note = aqt.mw.col.get_note(NoteId(note_info.anki_nid))
            card = note.cards()[0]
            card.queue = QUEUE_TYPE_SUSPENDED
            aqt.mw.col.update_card(card)

            # Mock client methods
            deck = DeckFactory.create(ah_did=ah_did)
            mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[deck])
            mocker.patch.object(AnkiHubClient, "get_deck_by_id", return_value=deck)

            # ... Mock get_pending_notes_actions_for_deck to return an unsuspend action for the note
            notes_action = NotesAction(action=NotesActionChoices.UNSUSPEND, note_ids=[note_info.ah_nid])
            mocker.patch.object(
                AnkiHubClient,
                "get_pending_notes_actions_for_deck",
                return_value=[notes_action],
            )

            # Sync
            sync_with_ankihub()

            # Assert that the cards of the note get unsuspended if its the AnKing deck which was synced.
            # (We don't support notes actions for other decks yet.)
            def cards_of_note_are_unsuspended() -> bool:
                cards = note.cards()
                return all(not card.queue == QUEUE_TYPE_SUSPENDED for card in cards)

            if is_for_anking_deck:
                qtbot.wait_until(cards_of_note_are_unsuspended)
            else:
                qtbot.wait(500)
                assert not cards_of_note_are_unsuspended()

    def test_exception_is_not_backpropagated_to_caller(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        mock_client_methods_called_during_ankihub_sync: None,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Mock a client function which is called in sync_with_ankihub to raise an exception.
            exception_message = "test exception"

            mocker.patch.object(
                AnkiHubClient,
                "get_deck_subscriptions",
                side_effect=Exception(exception_message),
            )

            # Set up the on_done callback
            future: Optional[Future] = None

            def on_done(future_: Future) -> None:
                nonlocal future
                future = future_

            # Call sync_with_ankihub. This shouldn't raise an exception.
            ankihub_sync.sync_with_ankihub(on_done=on_done)

            qtbot.wait_until(lambda: future is not None)

            # Assert that the future contains the exception and that it contains the expected message.
            assert future.exception().args[0] == exception_message

    @pytest.mark.qt_no_exception_capture
    def test_schema_to_do_full_upload_for_once_updated(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        mocker: MockerFixture,
        mock_client_methods_called_during_ankihub_sync: None,
        sync_with_ankihub: SyncWithAnkiHub,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            anki_did, ah_did = install_sample_ah_deck()

            deck = DeckFactory.create(ah_did=ah_did)
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_subscriptions",
                return_value=[deck],
            )
            mocker.patch.object(AnkiHubClient, "get_deck_by_id", return_value=deck)

            config.save_token("test_token")

            sync_with_ankihub()
            assert not config.schema_to_do_full_upload_for_once()

            updated_schema = int(time())

            def side_effect(*args, **kwargs) -> None:
                mw.col.db.execute("update col set scm = ?", updated_schema)
                kwargs["on_done"](future_with_result(None))

            check_and_install_new_deck_subscriptions_mock = mocker.patch(
                "ankihub.gui.operations.ankihub_sync.check_and_install_new_deck_subscriptions"
            )
            check_and_install_new_deck_subscriptions_mock.side_effect = side_effect
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_subscriptions",
                return_value=[],
            )

            sync_with_ankihub()
            assert config.schema_to_do_full_upload_for_once() == updated_schema

    @pytest.mark.qt_no_exception_capture
    @pytest.mark.parametrize(
        "logged_into_ankiweb, accept_full_sync_required_dialog",
        [
            (False, None),
            (True, True),
            (True, False),
        ],
    )
    def test_sync_change_requiring_full_sync(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        import_ah_note_type: ImportAHNoteType,
        mocker: MockerFixture,
        mock_client_methods_called_during_ankihub_sync: None,
        sync_with_ankihub: SyncWithAnkiHub,
        logged_into_ankiweb: bool,
        accept_full_sync_required_dialog: Optional[bool],
    ):
        with anki_session_with_addon_data.profile_loaded():
            deck = DeckFactory.create()
            install_ah_deck(ah_did=deck.ah_did)

            # Mock deck update to return note with changed note type
            nid = ankihub_db.anki_nids_for_ankihub_deck(deck.ah_did)[0]
            note_info = ankihub_db.note_data(nid)
            original_note_type_id = note_info.mid
            new_note_type = import_ah_note_type(ah_did=deck.ah_did, force_new=True)
            note_info.mid = new_note_type["id"]

            self.mock_deck_update_client_methods(
                deck=deck, notes=[note_info], note_types=[new_note_type], mocker=mocker
            )

            config.save_token("test_token")

            mocker.patch(
                "ankihub.gui.operations.ankihub_sync.logged_into_ankiweb",
                return_value=logged_into_ankiweb,
            )

            def close_dialog(self: ChangesRequireFullSyncDialog) -> None:
                if accept_full_sync_required_dialog:
                    self.accept()
                else:
                    self.reject()

            mocker.patch.object(ChangesRequireFullSyncDialog, "show", close_dialog)

            # Sync with AnkiHub
            sync_with_ankihub()

            note = aqt.mw.col.get_note(NoteId(note_info.anki_nid))
            if not logged_into_ankiweb or accept_full_sync_required_dialog:
                assert note.mid == new_note_type["id"]

                # If the user is logged into AnkiWeb, a full upload to AnkiWeb should be done
                assert bool(config.schema_to_do_full_upload_for_once()) == logged_into_ankiweb
            else:
                assert note.mid == original_note_type_id
                assert not config.schema_to_do_full_upload_for_once()

    @pytest.mark.qt_no_exception_capture
    def test_with_exception_in_deck_updater(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        mock_client_methods_called_during_ankihub_sync: None,
        sync_with_ankihub: SyncWithAnkiHub,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(
                _AnkiHubDeckUpdater,
                "update_decks_and_media",
                side_effect=Exception("test exception"),
            )

            with pytest.raises(Exception, match="test exception"):
                sync_with_ankihub()

    def mock_deck_update_client_methods(
        self,
        deck: Deck,
        notes: List[NoteInfo],
        note_types: List[NotetypeDict],
        mocker: MockerFixture,
    ) -> None:
        mocker.patch.object(
            AnkiHubClient,
            "get_deck_subscriptions",
            return_value=[deck],
        )

        mocker.patch.object(AnkiHubClient, "get_deck_by_id", return_value=deck)

        mocker.patch.object(
            AnkiHubClient,
            "get_note_types_dict_for_deck",
            return_value={note_type["id"]: note_type for note_type in note_types},
        )

        latest_update = datetime.now()
        mocker.patch.object(
            AnkiHubClient,
            "get_deck_updates",
            return_value=DeckUpdates(
                latest_update=latest_update,
                protected_fields={},
                protected_tags=[],
                notes=notes,
            ),
        )


def _future_from_callback(callback: Any) -> Future:
    return callback.kwargs.get("future") or callback.args[0]


class TestGetSyncStatus:
    """Tests for the get_sync_status wrapper which - unlike Anki's version - always calls its callback,
    reporting AnkiWeb status errors as an AnkiWebSyncStatusError."""

    def test_without_ankiweb_auth(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            mocker.patch.object(mw.pm, "sync_auth", return_value=None)
            sync_status_mock = mocker.patch.object(mw.col, "sync_status")

            with qtbot.wait_callback() as callback:
                ankihub_sync.get_sync_status(mw, callback)

            future = _future_from_callback(callback)
            assert future.result().required == SyncStatus.NO_CHANGES

            # AnkiWeb is not contacted when the user is not logged into it.
            sync_status_mock.assert_not_called()

    def test_with_successful_status_check(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            auth = SyncAuth(hkey="test_hkey")
            mocker.patch.object(mw.pm, "sync_auth", return_value=auth)
            sync_status_mock = mocker.patch.object(
                mw.col, "sync_status", return_value=SyncStatus(required=SyncStatus.NORMAL_SYNC)
            )

            with qtbot.wait_callback() as callback:
                ankihub_sync.get_sync_status(mw, callback)

            future = _future_from_callback(callback)
            assert future.result().required == SyncStatus.NORMAL_SYNC
            sync_status_mock.assert_called_once_with(auth)

    def test_with_failing_status_check(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            mocker.patch.object(mw.pm, "sync_auth", return_value=SyncAuth(hkey="test_hkey"))
            exception = Exception("AnkiWeb is down")
            mocker.patch.object(mw.col, "sync_status", side_effect=exception)

            with qtbot.wait_callback() as callback:
                ankihub_sync.get_sync_status(mw, callback)

            future = _future_from_callback(callback)
            raised = future.exception()
            assert isinstance(raised, AnkiWebSyncStatusError)
            assert raised.original_exception is exception
            assert raised.__cause__ is exception
            assert str(raised) == "AnkiWeb is down"


@pytest.mark.qt_no_exception_capture
class TestSyncWithAnkiHubAnkiWebStatusErrors:
    """Tests for how sync_with_ankihub deals with failures of the AnkiWeb sync status check.
    Such failures used to make the sync end without ever calling its on_done callback."""

    @pytest.mark.parametrize("report_ankiweb_errors", [True, False])
    def test_status_error_before_ankiweb_sync(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        report_ankiweb_errors: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            mocker.patch.object(mw.pm, "sync_auth", return_value=SyncAuth(hkey="test_hkey"))
            exception = Exception("AnkiWeb is down")
            mocker.patch.object(mw.col, "sync_status", side_effect=exception)

            handle_sync_error_mock = mocker.patch("ankihub.gui.operations.ankihub_sync.handle_sync_error")
            get_deck_subscriptions_mock = mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[])

            with qtbot.wait_callback() as callback:
                ankihub_sync.sync_with_ankihub(on_done=callback, report_ankiweb_errors=report_ankiweb_errors)

            # The sync ends without an error - the AnkiWeb problem is not an AnkiHub sync failure.
            future = _future_from_callback(callback)
            assert future.result() is None

            # The AnkiHub sync itself is not attempted.
            get_deck_subscriptions_mock.assert_not_called()

            # The original exception is reported to the user via Anki, unless the caller opted out.
            if report_ankiweb_errors:
                handle_sync_error_mock.assert_called_once_with(mw, exception)
            else:
                handle_sync_error_mock.assert_not_called()

    def test_status_error_after_ankiweb_sync(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            mocker.patch.object(mw.pm, "sync_auth", return_value=SyncAuth(hkey="test_hkey"))
            # The first status check requires a full sync, the second one (after the AnkiWeb sync) fails.
            exception = Exception("AnkiWeb is down")
            mocker.patch.object(
                mw.col,
                "sync_status",
                side_effect=[SyncStatus(required=SyncStatus.FULL_SYNC), exception],
            )
            self._mock_ankiweb_sync(mocker)

            handle_sync_error_mock = mocker.patch("ankihub.gui.operations.ankihub_sync.handle_sync_error")
            get_deck_subscriptions_mock = mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[])

            with qtbot.wait_callback() as callback:
                ankihub_sync.sync_with_ankihub(on_done=callback)

            # Errors of the status check after the AnkiWeb sync are passed to on_done instead of being
            # reported to the user, so that the caller can decide what to do with them.
            future = _future_from_callback(callback)
            raised = future.exception()
            assert isinstance(raised, AnkiWebSyncStatusError)
            assert raised.original_exception is exception
            handle_sync_error_mock.assert_not_called()

            get_deck_subscriptions_mock.assert_not_called()

    def test_full_sync_still_required_after_ankiweb_sync(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            mocker.patch.object(mw.pm, "sync_auth", return_value=SyncAuth(hkey="test_hkey"))
            # The user cancelled the full sync, so a full sync is still required afterwards.
            mocker.patch.object(mw.col, "sync_status", return_value=SyncStatus(required=SyncStatus.FULL_SYNC))
            sync_with_ankiweb_mock = self._mock_ankiweb_sync(mocker)

            get_deck_subscriptions_mock = mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[])

            with qtbot.wait_callback() as callback:
                ankihub_sync.sync_with_ankihub(on_done=callback)

            future = _future_from_callback(callback)
            assert isinstance(future.exception(), FullSyncCancelled)

            assert sync_with_ankiweb_mock.call_count == 1
            get_deck_subscriptions_mock.assert_not_called()

    def test_sync_continues_after_ankiweb_full_sync(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        mock_client_methods_called_during_ankihub_sync: None,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            config.save_token("test_token")

            # The sync completes here, so prevent the post-sync tasks from running after the test
            # (and its mocks) are gone.
            mocker.patch("ankihub.gui.operations.ankihub_sync._schedule_post_sync_tasks")

            mocker.patch.object(mw.pm, "sync_auth", return_value=SyncAuth(hkey="test_hkey"))
            mocker.patch.object(
                mw.col,
                "sync_status",
                side_effect=[
                    SyncStatus(required=SyncStatus.FULL_SYNC),
                    SyncStatus(required=SyncStatus.NO_CHANGES),
                ],
            )
            sync_with_ankiweb_mock = self._mock_ankiweb_sync(mocker)

            get_deck_subscriptions_mock = mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[])

            with qtbot.wait_callback() as callback:
                ankihub_sync.sync_with_ankihub(on_done=callback)

            future = _future_from_callback(callback)
            future.result()  # raises if there is an exception

            assert sync_with_ankiweb_mock.call_count == 1
            get_deck_subscriptions_mock.assert_called_once()

    def _mock_ankiweb_sync(self, mocker: MockerFixture) -> Mock:
        """Mock the AnkiWeb sync so that it immediately calls its callback."""
        return mocker.patch(
            "ankihub.gui.operations.ankihub_sync.sync_with_ankiweb",
            side_effect=lambda on_done: on_done(),
        )


@pytest.mark.qt_no_exception_capture
class TestMaybeSyncWithAnkiHub:
    def test_ankiweb_status_errors_are_not_reported_during_auto_sync(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        """AnkiWeb errors are reported by Anki itself when it syncs with AnkiWeb after the AnkiHub sync,
        so the auto sync must not report them a second time."""
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            config.save_token("test_token")
            config.public_config["auto_sync"] = "on_ankiweb_sync"

            mocker.patch.object(mw.pm, "sync_auth", return_value=SyncAuth(hkey="test_hkey"))
            mocker.patch.object(mw.col, "sync_status", side_effect=Exception("AnkiWeb is down"))

            handle_sync_error_mock = mocker.patch("ankihub.gui.operations.ankihub_sync.handle_sync_error")

            with qtbot.wait_callback() as callback:
                _maybe_sync_with_ankihub(on_done=callback)

            future = _future_from_callback(callback)
            assert future.result() is None

            handle_sync_error_mock.assert_not_called()


def test_uninstalling_deck_removes_related_deck_extension_from_config(
    anki_session_with_addon_data: AnkiSession, install_ah_deck: InstallAHDeck
):
    with anki_session_with_addon_data.profile_loaded():
        ah_did = install_ah_deck()
        deck_extension = DeckExtensionFactory.create(
            ah_did=ah_did,
        )
        config.create_or_update_deck_extension_config(deck_extension)

        # sanity check
        assert config.deck_extensions_ids_for_ah_did(ah_did) == [deck_extension.id]

        uninstall_deck(ah_did)
        assert config.deck_extensions_ids_for_ah_did(ah_did) == []


@pytest.mark.qt_no_exception_capture
class TestAutoSync:
    def test_with_on_ankiweb_sync_config_option(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        mock_client_methods_called_during_ankihub_sync: None,
        qtbot: QtBot,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            # Mock the syncs.
            self._mock_syncs_and_check_new_subscriptions(mocker)

            # Setup the auto sync.
            _setup_ankihub_sync_on_ankiweb_sync()

            # Set the auto sync config option.
            config.public_config["auto_sync"] = "on_ankiweb_sync"

            # Trigger the AnkiWeb sync.
            with qtbot.wait_callback() as callback:
                mw._sync_collection_and_media(after_sync=callback)

            # Assert that both syncs were called.
            assert self.check_and_install_new_deck_subscriptions_mock.call_count == 1
            assert self.udpate_decks_and_media_mock.call_count == 1
            assert self.ankiweb_sync_mock.call_count == 1

    def test_with_never_option(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            # Mock the syncs.
            self._mock_syncs_and_check_new_subscriptions(mocker)

            # Setup the auto sync.
            _setup_ankihub_sync_on_ankiweb_sync()

            # Set the auto sync config option.
            config.public_config["auto_sync"] = "never"

            # Trigger the AnkiWeb sync.
            with qtbot.wait_callback() as callback:
                mw._sync_collection_and_media(after_sync=callback)

            # Assert that only the AnkiWeb sync was called.
            assert self.udpate_decks_and_media_mock.call_count == 0
            assert self.check_and_install_new_deck_subscriptions_mock.call_count == 0
            assert self.ankiweb_sync_mock.call_count == 1

    def test_with_on_startup_option(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        mock_client_methods_called_during_ankihub_sync: None,
        qtbot: QtBot,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            # Mock the syncs.
            self._mock_syncs_and_check_new_subscriptions(mocker)

            # Setup the auto sync.
            _setup_ankihub_sync_on_ankiweb_sync()

            # Set the auto sync config option.
            config.public_config["auto_sync"] = "on_startup"

            # Trigger the AnkiWeb sync.
            with qtbot.wait_callback() as callback:
                mw._sync_collection_and_media(after_sync=callback)

            # Assert that both syncs were called.
            assert self.udpate_decks_and_media_mock.call_count == 1
            assert self.ankiweb_sync_mock.call_count == 1

            # Assert that the new deck subscriptions operation was called.
            self.check_and_install_new_deck_subscriptions_mock.call_count == 1

            # Trigger the AnkiWeb sync again.
            with qtbot.wait_callback() as callback:
                mw._sync_collection_and_media(after_sync=callback)

            # Assert that only the AnkiWeb sync was called the second time.
            assert self.udpate_decks_and_media_mock.call_count == 1
            assert self.ankiweb_sync_mock.call_count == 2

            assert self.check_and_install_new_deck_subscriptions_mock.call_count == 1

    def test_with_user_not_being_logged_in(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        mock_client_methods_called_during_ankihub_sync: None,
        qtbot: QtBot,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            # Mock the syncs.
            self._mock_syncs_and_check_new_subscriptions(mocker)

            # Set the token to None
            mocker.patch.object(config, "token", return_value=None)

            display_login_mock = mocker.patch.object(AnkiHubLogin, "display_login")

            # Setup the auto sync.
            _setup_ankihub_sync_on_ankiweb_sync()

            # Set the auto sync config option.
            config.public_config["auto_sync"] = "on_ankiweb_sync"

            # Trigger the AnkiWeb sync.
            mw._sync_collection_and_media(after_sync=mocker.stub())
            qtbot.wait(500)

            # Assert that the login dialog was displayed.
            assert display_login_mock.call_count == 1

            # Assert that the he AnkiWeb sync was run
            assert self.ankiweb_sync_mock.call_count == 1

            # Assert that the AnkiHub sync was not run.
            assert self.check_and_install_new_deck_subscriptions_mock.call_count == 0
            assert self.udpate_decks_and_media_mock.call_count == 0

    def _mock_syncs_and_check_new_subscriptions(self, mocker: MockerFixture):
        # Mock the token so that the AnkiHub sync is not skipped.
        mocker.patch.object(config, "token", return_value="test_token")

        # Mock update_decks_and_media so it does nothing.
        self.udpate_decks_and_media_mock = mocker.patch.object(ah_deck_updater, "update_decks_and_media")

        # Mock the AnkiWeb sync so it only calls its callback on the main thread.
        def run_callback_on_main(*args, **kwargs) -> None:
            on_done = kwargs["on_done"]
            aqt.mw.taskman.run_on_main(on_done)

        self.ankiweb_sync_mock = mocker.patch.object(aqt.sync, "sync_collection", side_effect=run_callback_on_main)
        # ... and reload aqt.main so the mock is used.
        importlib.reload(aqt.main)

        # Mock the aqt.mw.reset method which is called after the AnkiWeb sync to refresh Anki's UI.
        # Otherwise it causes exceptions in the qt event loop when it is called after Anki is closed.
        mocker.patch.object(aqt.mw, "reset")

        # Mock the new deck subscriptions operation to just call its callback.
        self.check_and_install_new_deck_subscriptions_mock = mocker.patch(
            "ankihub.gui.operations.ankihub_sync.check_and_install_new_deck_subscriptions"
        )
        self.check_and_install_new_deck_subscriptions_mock.side_effect = lambda *args, **kwargs: kwargs["on_done"](
            future_with_result(None)
        )


class TestAutoSyncRateLimit:
    @pytest.mark.parametrize(
        "delay_between_syncs_in_seconds, expected_call_count",
        [
            # When the delay is less than the rate limit, the sync should be called only once.
            (0.0, 1),
            # When the delay is higher than the rate limit, the sync should be called twice.
            (SYNC_RATE_LIMIT_SECONDS + 0.1, 2),
        ],
    )
    def test_rate_limit(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        mock_ankihub_sync_dependencies,
        delay_between_syncs_in_seconds: float,
        expected_call_count: int,
    ):
        # Run the entry point so that the auto sync and rate limit is set up.
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            sync_with_ankihub_mock = mocker.patch("ankihub.gui.auto_sync.sync_with_ankihub")

            # Trigger the sync two times, with a delay in between.
            aqt.mw._sync_collection_and_media(lambda: None)
            qtbot.wait(int(delay_between_syncs_in_seconds * 1000))
            aqt.mw._sync_collection_and_media(lambda: None)

            # Let the tasks run.
            qtbot.wait(500)

            assert sync_with_ankihub_mock.call_count == expected_call_count


def test_optional_tag_suggestion_dialog(
    anki_session_with_addon_data: AnkiSession,
    qtbot: QtBot,
    mocker: MockerFixture,
    import_ah_note: ImportAHNote,
    next_deterministic_uuid,
):
    anki_session = anki_session_with_addon_data

    with anki_session.profile_loaded():
        # Create 3 notes
        ah_did = next_deterministic_uuid()
        notes: List[Note] = []
        note_infos: List[NoteInfo] = []
        for _ in range(3):
            note_info = import_ah_note(ah_did=ah_did)
            note = aqt.mw.col.get_note(NoteId(note_info.anki_nid))
            note_infos.append(note_info)
            notes.append(note)

        # The first note has an optional tag associated with a valid tag group
        notes[0].tags = [
            f"{TAG_FOR_OPTIONAL_TAGS}::VALID::tag1",
        ]
        notes[0].flush()

        # The second note has an optional tag associated with an invalid tag group
        notes[1].tags = [
            f"{TAG_FOR_OPTIONAL_TAGS}::INVALID::tag1",
        ]
        notes[1].flush()

        # The third note has no optional tags
        notes[2].tags = []
        notes[2].flush()

        # Mock client methods
        mocker.patch.object(
            AnkiHubClient,
            "get_deck_extensions",
            return_value=[],
        )

        mocker.patch.object(
            AnkiHubClient,
            "prevalidate_tag_groups",
            return_value=[
                TagGroupValidationResponse(
                    tag_group_name="VALID",
                    deck_extension_id=1,
                    success=True,
                    errors=[],
                ),
                TagGroupValidationResponse(
                    tag_group_name="INVALID",
                    deck_extension_id=2,
                    success=False,
                    errors=["error message"],
                ),
            ],
        )

        # Open the dialog
        dialog = OptionalTagsSuggestionDialog(parent=aqt.mw, nids=[note.id for note in notes])
        dialog.show()

        qtbot.wait(500)

        # Assert that the dialog is in the correct state
        # Items are sorted alphabetically and tooltips contain error messages if the tag group is invalid.
        assert dialog.tag_group_list.count() == 2
        assert dialog.tag_group_list.item(0).text() == "INVALID"
        assert "error message" in dialog.tag_group_list.item(0).toolTip()
        assert dialog.tag_group_list.item(1).text() == "VALID"
        assert dialog.tag_group_list.item(1).toolTip() == ""
        assert dialog.submit_btn.isEnabled()

        suggest_optional_tags_mock = mocker.patch.object(
            AnkiHubClient,
            "suggest_optional_tags",
        )

        # Select the "VALID" tag group and click the submit button
        dialog.tag_group_list.item(1).setSelected(True)

        qtbot.mouseClick(dialog.submit_btn, Qt.MouseButton.LeftButton)
        qtbot.wait_until(lambda: suggest_optional_tags_mock.call_count == 1)

        # Assert that the suggest_optional_tags function was called with the correct arguments.
        # Suggestions should be created for all notes, even if they don't have optional tags.
        # (To make it possible to remove all optional tags from notes.)
        assert suggest_optional_tags_mock.call_args.kwargs == {
            "suggestions": [
                OptionalTagSuggestion(
                    tag_group_name="VALID",
                    deck_extension_id=1,
                    ah_nid=note_infos[0].ah_nid,
                    tags=["AnkiHub_Optional::VALID::tag1"],
                ),
                OptionalTagSuggestion(
                    tag_group_name="VALID",
                    deck_extension_id=1,
                    ah_nid=note_infos[1].ah_nid,
                    tags=[],
                ),
                OptionalTagSuggestion(
                    tag_group_name="VALID",
                    deck_extension_id=1,
                    ah_nid=note_infos[2].ah_nid,
                    tags=[],
                ),
            ],
            "auto_accept": False,
        }


@pytest.mark.qt_no_exception_capture
def test_reset_optional_tags_action(
    anki_session_with_addon_data: AnkiSession,
    qtbot: QtBot,
    mocker: MockerFixture,
    install_sample_ah_deck: InstallSampleAHDeck,
):
    entry_point.run()

    with anki_session_with_addon_data.profile_loaded():
        mw = anki_session_with_addon_data.mw

        _, ah_did = install_sample_ah_deck()

        config.create_or_update_deck_extension_config(
            DeckExtension(
                id=1,
                ah_did=ah_did,
                owner_id=1,
                name="test99",
                tag_group_name="test99",
                description="",
                user_relation=UserDeckExtensionRelation.SUBSCRIBER,
            )
        )

        # add a note with an optional tag that should be reset
        nids = mw.col.find_notes("")
        nid = nids[0]

        note = mw.col.get_note(nid)
        note.tags = [f"{TAG_FOR_OPTIONAL_TAGS}::test99::test1"]
        note.flush()

        # create other note that should not be affected by the reset
        other_note = mw.col.new_note(mw.col.models.by_name("Basic"))
        other_note.tags = [f"{TAG_FOR_OPTIONAL_TAGS}::test99::test2"]
        mw.col.add_note(other_note, DeckId(1))

        # mock the choose_list function to always return the first item
        choose_list_mock = mocker.patch(
            "ankihub.gui.browser.browser.choose_list",
            return_value=0,
        )

        # mock the ask_user function to always confirm the reset
        mocker.patch("ankihub.gui.browser.browser.ask_user", return_value=True)

        # mock the is_logged_in function to always return True
        is_logged_in_mock = mocker.patch.object(
            config,
            "is_logged_in",
            return_value=True,
        )

        # mock method of ah_deck_updater
        update_decks_and_media_mock = mocker.patch.object(
            ah_deck_updater,
            "update_decks_and_media",
        )

        # run the reset action
        browser: Browser = dialogs.open("Browser", mw)
        qtbot.wait(300)

        _on_reset_optional_tags_action(browser)
        qtbot.wait(300)

        # assert that the ui behaved as expected
        assert choose_list_mock.call_count == 1
        assert choose_list_mock.call_args.kwargs["choices"] == ["test99 (Testdeck)"]

        # assert that the note was reset
        note = mw.col.get_note(nid)
        assert note.tags == []

        # At least once from the reset action; Intercom (and other hooks) may also
        # call is_logged_in when mw.reset() re-renders the deck browser after sync.
        assert is_logged_in_mock.call_count >= 1
        assert update_decks_and_media_mock.call_count == 1

        # the other note should not be affected, because it is in a different deck
        assert mw.col.get_note(other_note.id).tags == [f"{TAG_FOR_OPTIONAL_TAGS}::test99::test2"]


class TestMediaSyncMediaDownload:
    def test_download_media(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            _, ah_did = install_sample_ah_deck()

            # Mock client to return a deck media update
            latest_media_update = datetime.now()
            deck_media = DeckMediaFactory.create(
                name="image.png",
                modified=latest_media_update,
                referenced_on_accepted_note=True,
                exists_on_s3=True,
                download_enabled=True,
            )
            get_deck_media_updates_mock = mocker.patch.object(
                AnkiHubClient,
                "get_deck_media_updates",
                return_value=[
                    DeckMediaUpdateChunk(media=[deck_media], latest_update=latest_media_update),
                ],
            )

            # Add a note to the deck which references the test media
            import_ah_note(
                ah_did=ah_did,
                note_data=NoteInfoFactory.create(
                    fields=[Field(name="Front", value='<img src="image.png">'), Field(name="Back", value="")],
                ),
            )

            # Mock the client method for downloading media
            download_media_mock = mocker.patch.object(AnkiHubClient, "download_media")

            # Start the media sync and wait for it to finish
            media_sync.start_media_download()
            qtbot.wait_until(lambda: media_sync._download_in_progress is False)

            # Assert the client methods were called with the correct arguments
            get_deck_media_updates_mock.assert_called_once_with(
                ah_did,
                since=None,
            )
            download_media_mock.assert_called_once_with(["image.png"], ah_did, media_sync._on_downloaded_file)

            # Assert that the deck media was added to the database
            assert ankihub_db.downloadable_media_for_ankihub_deck(ah_did) == [deck_media]
            assert ankihub_db.media_names_exist_for_ankihub_deck(ah_did=ah_did, media_names={deck_media.name}) == {
                deck_media.name: True
            }

            # Assert that the latest media update time was updated in the config
            assert config.deck_config(ankihub_did=ah_did).latest_media_update == latest_media_update

    def test_download_media_with_no_updates(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            _, ah_did = install_sample_ah_deck()

            # Mock client to return an empty deck media update
            get_deck_media_updates_mock = mocker.patch.object(
                AnkiHubClient,
                "get_deck_media_updates",
                return_value=[DeckMediaUpdateChunk(media=[], latest_update=datetime.now())],
            )

            # Mock the client method for downloading media
            download_media_mock = mocker.patch.object(AnkiHubClient, "download_media")

            # Start the media sync and wait for it to finish
            media_sync.start_media_download()
            qtbot.wait_until(lambda: media_sync._download_in_progress is False)

            # Assert the client methods were called with the correct arguments
            get_deck_media_updates_mock.assert_called_once_with(
                ah_did,
                since=None,
            )
            download_media_mock.assert_not_called()

    def test_download_media_with_filtering_by_referenced_media(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        """Test that media download now filters by media actually referenced in notes."""

        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            _, ah_did = install_sample_ah_deck()

            latest_media_update = datetime.now()
            referenced_media = DeckMediaFactory.create(
                name="referenced_image.png",
                modified=latest_media_update,
                referenced_on_accepted_note=True,
                exists_on_s3=True,
                download_enabled=True,
            )
            unreferenced_media = DeckMediaFactory.create(
                name="unreferenced_image.png",
                modified=latest_media_update,
                referenced_on_accepted_note=True,
                exists_on_s3=True,
                download_enabled=True,
            )

            get_deck_media_updates_mock = mocker.patch.object(
                AnkiHubClient,
                "get_deck_media_updates",
                return_value=[
                    DeckMediaUpdateChunk(
                        media=[referenced_media, unreferenced_media], latest_update=latest_media_update
                    ),
                ],
            )

            # Add a note to the deck which references only one of the media files
            import_ah_note(
                ah_did=ah_did,
                note_data=NoteInfoFactory.create(
                    fields=[
                        Field(name="Front", value='<img src="referenced_image.png">'),
                        Field(name="Back", value=""),
                    ],
                ),
            )

            download_media_mock = mocker.patch.object(AnkiHubClient, "download_media")

            media_sync.start_media_download()
            qtbot.wait_until(lambda: media_sync._download_in_progress is False)

            # Assert the client methods were called with the correct arguments
            get_deck_media_updates_mock.assert_called_once_with(
                ah_did,
                since=None,
            )

            # Should only download the referenced media, not the unreferenced one
            download_media_mock.assert_called_once_with(
                ["referenced_image.png"], ah_did, media_sync._on_downloaded_file
            )

            # Assert that both media were added to the database (this happens before filtering)
            db_media = ankihub_db.downloadable_media_for_ankihub_deck(ah_did)
            assert len(db_media) == 2
            media_names = {m.name for m in db_media}
            assert media_names == {"referenced_image.png", "unreferenced_image.png"}

    def test_collection_not_available_exception_is_recorded(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        mocker: MockerFixture,
        qtbot: QtBot,
    ):
        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            _, _ = install_sample_ah_deck()
            latest_media_update = datetime.now()
            media = DeckMediaFactory.create(
                name="test.png",
                modified=latest_media_update,
                referenced_on_accepted_note=True,
                exists_on_s3=True,
                download_enabled=True,
            )
            mocker.patch.object(
                AnkiHubClient,
                "get_deck_media_updates",
                return_value=[
                    DeckMediaUpdateChunk(media=[media], latest_update=latest_media_update),
                ],
            )
            # Simulate closed collection
            mocker.patch("aqt.mw.col", None)
            with qtbot.captureExceptions() as exceptions:
                media_sync.start_media_download()
                qtbot.wait_until(lambda: media_sync._download_in_progress is False)
            # Exception is reported by the dialog but not raised
            assert len(exceptions) == 0
            assert isinstance(media_sync._errors[0], CollectionNotAvailableError)


@fixture
def mock_client_media_upload(mocker: MockerFixture) -> Iterator[Mock]:
    """Setup a temporary media folder and mock client methods used for uploading media.
    Returns a mock for the _upload_file_to_s3_with_reusable_presigned_url method,
    which takes a filepath argument for the file to upload.
    This fixture also mocks the os.remove function so that the file to upload is not deleted
    by the client.
    """
    upload_file_to_s3_with_reusable_presigned_url_mock = mocker.patch.object(
        AnkiHubClient, "_upload_file_to_s3_with_reusable_presigned_url"
    )
    mocker.patch.object(AnkiHubClient, "_get_presigned_url_for_multiple_uploads")
    mocker.patch.object(AnkiHubClient, "media_upload_finished")

    # Mock os.remove so the zip is not deleted
    mocker.patch("os.remove")

    # Create a temporary media folder and copy the test media files to it.
    # Patch the media folder path to point to the temporary folder.
    # Clean up with ignore_errors=True rather than TemporaryDirectory's context
    # manager: background media-sync tasks can still be writing here at teardown,
    # and a strict rmtree would then race them and fail with "Directory not empty".
    tmp_dir = tempfile.mkdtemp()
    try:
        for file in (TEST_DATA_PATH / "media").glob("*"):
            shutil.copy(file, Path(tmp_dir) / file.name)

        mocker.patch("anki.media.MediaManager.dir", return_value=tmp_dir)

        yield upload_file_to_s3_with_reusable_presigned_url_mock
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


class TestSuggestionsWithMedia:
    def test_suggest_note_update_with_media(
        self,
        anki_session_with_addon_data: AnkiSession,
        mock_client_media_upload: Mock,
        import_ah_note: ImportAHNote,
        create_change_suggestion: CreateChangeSuggestion,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            note_data = import_ah_note()
            note = mw.col.get_note(NoteId(note_data.anki_nid))

            # Add media reference to a note
            media_file_name = "testfile_1.jpeg"
            note["Front"] = f'<img src="{media_file_name}">'
            note.flush()

            # Create a suggestion for the note
            create_change_suggestion_mock = create_change_suggestion(note, wait_for_media_upload=True)

            # Assert that the suggestion was created with the correct media file name
            expected_file_name = self._new_media_file_name(media_file_name)
            self._assert_media_names_on_note_and_suggestion_as_expected(
                note=note,
                suggestion_request_mock=create_change_suggestion_mock,
                expected_media_name=expected_file_name,
            )
            self._assert_media_name_in_zip_as_expected(
                upload_request_mock=mock_client_media_upload,  # type: ignore
                expected_media_name=expected_file_name,
            )

    def _new_media_file_name(self, file_name: str) -> str:
        """Return the file name the media file should have when the image was uploaded to S3."""
        media_dir = Path(aqt.mw.col.media.dir())
        media_file_path = media_dir / file_name
        suffix = (
            ".webp"
            if AnkiHubClient()._media_file_should_be_converted_to_webp(media_file_path)
            else media_file_path.suffix
        )
        result = md5_file_hash(media_file_path) + suffix
        return result

    def test_suggest_new_note_with_media(
        self,
        anki_session_with_addon_data: AnkiSession,
        mock_client_media_upload: Mock,
        install_ah_deck: InstallAHDeck,
        import_ah_note_type: ImportAHNoteType,
        create_new_note_suggestion: CreateNewNoteSuggestion,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            ah_did = install_ah_deck()
            note_type = import_ah_note_type(ah_did=ah_did)

            # Add media reference to a note
            media_file_name = "testfile_1.jpeg"
            note = mw.col.new_note(note_type)
            note["Front"] = f'<img src="{media_file_name}">'
            mw.col.add_note(note, config.deck_config(ah_did).anki_id)

            # Create a suggestion for the note
            create_new_note_suggestion_mock = create_new_note_suggestion(
                note=note, ah_did=ah_did, wait_for_media_upload=True
            )

            # Assert that the suggestion was created with the correct media file name
            expected_file_name = self._new_media_file_name(media_file_name)
            self._assert_media_names_on_note_and_suggestion_as_expected(
                note=note,
                suggestion_request_mock=create_new_note_suggestion_mock,
                expected_media_name=expected_file_name,
            )
            self._assert_media_name_in_zip_as_expected(
                upload_request_mock=mock_client_media_upload,  # type: ignore
                expected_media_name=expected_file_name,
            )

    def test_do_not_upload_files_which_already_exist_in_deck(
        self,
        anki_session_with_addon_data: AnkiSession,
        mock_client_media_upload: Mock,
        import_ah_note: ImportAHNote,
        create_change_suggestion: CreateChangeSuggestion,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            # Import a note with a media reference
            existing_media_name = "foo.mp3"
            import_ah_note(
                note_data=NoteInfoFactory.create(
                    fields=[
                        Field(name="Front", value="front"),
                        Field(
                            name="Back",
                            value=f"[sound:{existing_media_name}]",
                        ),
                    ]
                )
            )

            # Create a note with a reference to the same media file
            note_data = import_ah_note()
            note = mw.col.get_note(NoteId(note_data.anki_nid))
            note["Front"] = f"[sound:{existing_media_name}]"
            note.flush()

            # Create a suggestion for the note
            create_change_suggestion_mock = create_change_suggestion(note=note, wait_for_media_upload=False)

            # Assert that the suggestion was created
            create_change_suggestion_mock.assert_called_once()

            # Assert the file was not uploaded to S3
            assert mock_client_media_upload.call_count == 0

    def test_with_file_not_existing_in_collection(
        self,
        anki_session_with_addon_data: AnkiSession,
        mock_client_media_upload: Mock,
        import_ah_note: ImportAHNote,
        create_change_suggestion: CreateChangeSuggestion,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            note_data = import_ah_note()
            note = mw.col.get_note(NoteId(note_data.anki_nid))

            # Add reference to a media file that does not exist locally to the note
            note_content = '<img src="this_file_is_not_in_the_local_collection.png">'
            note["Front"] = note_content
            note.flush()

            # Create a suggestion for the note
            create_change_suggestion_mock = create_change_suggestion(note=note, wait_for_media_upload=False)

            # Assert that the suggestion was created
            create_change_suggestion_mock.assert_called_once()

            # Assert the file was not uploaded to S3
            assert mock_client_media_upload.call_count == 0

            # Assert note content is unchanged
            note.load()
            assert note["Front"] == note_content

    def test_with_matching_file_existing_for_deck(
        self,
        anki_session_with_addon_data: AnkiSession,
        mock_client_media_upload: Mock,
        import_ah_note: ImportAHNote,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        create_change_suggestion: CreateChangeSuggestion,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            media_dir = Path(mw.col.media.dir())
            ah_did = next_deterministic_uuid()

            note_data = import_ah_note(ah_did=ah_did)

            # Two media files with the contents, one will be in the collection and the other in the database.
            media_file_in_db = "testfile_1.jpeg"
            media_file_in_collection = "testfile_1_copy.jpeg"
            media_file_in_db_path = TEST_DATA_PATH / "media" / media_file_in_db
            media_file_hash = md5_file_hash(media_file_in_db_path)

            # Add a deck media entry to the database
            ankihub_db.upsert_deck_media_infos(
                ankihub_did=ah_did,
                media_list=[
                    DeckMediaFactory.create(
                        name=media_file_in_db,
                        file_content_hash=media_file_hash,
                    )
                ],
            )

            # Add the media file copy to the collection
            shutil.copy(
                media_file_in_db_path,
                media_dir / media_file_in_collection,
            )

            # Create a suggestion for a note that references the media file in the collection
            note = mw.col.get_note(NoteId(note_data.anki_nid))
            note_content = f'<img src="{media_file_in_collection}">'
            note["Front"] = note_content
            note.flush()

            create_change_suggestion_mock = create_change_suggestion(note=note, wait_for_media_upload=False)

            # Assert that the suggestion was created.
            create_change_suggestion_mock.assert_called_once()  # type: ignore

            # Assert the file was not uploaded to S3.
            assert mock_client_media_upload.call_count == 0

            # Assert that the media reference was replaced with a reference to the existing
            # media file in the database with the same hash on the note and in the suggestion.
            self._assert_media_names_on_note_and_suggestion_as_expected(
                note=note,
                suggestion_request_mock=create_change_suggestion_mock,
                expected_media_name=media_file_in_db,
            )

            # Assert both media files exist in the collection.
            # The first one already existed and the second was created by copying the first one.
            assert (media_dir / media_file_in_collection).is_file()
            assert (media_dir / media_file_in_db).is_file()

    def _assert_media_names_on_note_and_suggestion_as_expected(
        self,
        note: Note,
        suggestion_request_mock: Mock,
        expected_media_name: str,
    ):
        # Assert that the media name in the note is as expected.
        note.load()
        media_name_in_note = list(get_media_names_from_note_field(note["Front"], {"latexsvg": False}))[0]
        assert media_name_in_note == expected_media_name

        # Assert that the media name in the suggestion is as expected.
        suggestion: Union[ChangeNoteSuggestion, NewNoteSuggestion] = None
        if "change_note_suggestion" in suggestion_request_mock.call_args.kwargs:
            suggestion = suggestion_request_mock.call_args.kwargs["change_note_suggestion"]
        else:
            suggestion = suggestion_request_mock.call_args.kwargs["new_note_suggestion"]

        first_field_value = suggestion.fields[0].value
        media_name_in_suggestion = list(get_media_names_from_note_field(first_field_value, {"latexsvg": False}))[0]
        assert media_name_in_suggestion == expected_media_name

    def _assert_media_name_in_zip_as_expected(
        self,
        upload_request_mock: Mock,
        expected_media_name: str,
    ) -> None:
        zipfile_name = upload_request_mock.call_args.kwargs["filepath"]
        media_dir = Path(aqt.mw.col.media.dir())
        path_to_created_zip_file: Path = media_dir / zipfile_name
        with ZipFile(path_to_created_zip_file, "r") as zfile:
            namelist = zfile.namelist()
            name_of_uploaded_media = namelist[0]

        assert name_of_uploaded_media == expected_media_name

    def test_collection_not_available_exception_is_recorded(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_sample_ah_deck: InstallSampleAHDeck,
        mock_client_media_upload: Mock,
        mocker: MockerFixture,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
    ):
        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            _, ah_did = install_sample_ah_deck()

            # Simulate closed collection
            def close_collection(*args, **kwargs):
                mocker.patch("aqt.mw.col", None)
                return {}

            mocker.patch.object(
                AnkiHubClient,
                "_get_presigned_url_for_multiple_uploads",
                side_effect=close_collection,
            )

            with qtbot.captureExceptions() as exceptions:
                media_sync.start_media_upload(["testfile_1.jpeg"], ah_did)
                qtbot.wait_until(lambda: media_sync._amount_uploads_in_progress == 0)

            # Exception is reported by the dialog but not raised
            assert len(exceptions) == 0
            assert isinstance(media_sync._errors[0], CollectionNotAvailableError)
            assert media_sync._dialog.error_label.text() == "Collection is unavailable."

            # Nothing was uploaded to S3
            assert mock_client_media_upload.call_count == 0


class TestAddonInstallAndUpdate:
    def test_install_and_update_addon(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
    ):
        """This test does not install the latest version of the add-on. It just tests
        that we are not breaking the add-on update process somehow."""

        assert aqt.mw.addonManager.allAddons() == []

        # Install the add-on
        with anki_session_with_addon_data.profile_loaded():
            result = aqt.mw.addonManager.install(file=str(ANKIHUB_ANKIADDON_FILE))
            assert isinstance(result, InstallOk)
            assert aqt.mw.addonManager.allAddons() == ["ankihub"]

        # Udpate the add-on
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            result = aqt.mw.addonManager.install(file=str(ANKIHUB_ANKIADDON_FILE))
            assert isinstance(result, InstallOk)
            assert aqt.mw.addonManager.allAddons() == ["ankihub"]

        # Start Anki
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            assert aqt.mw.addonManager.allAddons() == ["ankihub"]
            qtbot.wait(1000)


def test_check_and_prompt_for_updates_on_main_window(
    anki_session: AnkiSession,
):
    # Just check that the function did not change between Anki versions and that it does not throw an exception
    # when called.
    with anki_session.profile_loaded():
        utils.check_and_prompt_for_updates_on_main_window()


@pytest.mark.parametrize(
    "ah_nid, was_deleted_from_webapp",
    [
        (
            # This note was deleted from the webapp and is the first from the list of notes
            # in deleted_notes_from_anking_deck.json
            uuid.UUID("66973dbb-3a7a-4153-a944-4aa1f77ebc02"),
            True,
        ),
        (
            uuid.UUID("00000000-0000-0000-0000-000000000000"),
            False,
        ),
    ],
)
def test_handle_notes_deleted_from_webapp(
    anki_session_with_addon_data: AnkiSession,
    import_ah_note: ImportAHNote,
    ah_nid: uuid.UUID,
    was_deleted_from_webapp: bool,
):
    with anki_session_with_addon_data.profile_loaded():
        mw = anki_session_with_addon_data.mw

        # Import the note
        note_data = import_ah_note(ah_nid=ah_nid)

        # Make sure that the note has been added to the ankihub db
        assert ankihub_db.ankihub_nid_exists(ah_nid)

    # Run the entry point and load the profile to trigger the handling of the deleted notes.
    entry_point.run()
    with anki_session_with_addon_data.profile_loaded():
        # Assert that the note has been deleted from the ankihub db if it was deleted from the webapp
        assert not ankihub_db.ankihub_nid_exists(ah_nid) == was_deleted_from_webapp

        # Assert that ankihub_id field of the note has been cleared if the note was deleted from the webapp
        note = mw.col.get_note(NoteId(note_data.anki_nid))
        assert (note[ANKIHUB_NOTE_TYPE_FIELD_NAME] == "") == was_deleted_from_webapp

        # Assert that the note has a ankihub deleted tag if it was deleted from the webapp
        assert (TAG_FOR_DELETED_NOTES in note.tags) == was_deleted_from_webapp


def test_upload_logs_and_data(
    anki_session_with_addon_data: AnkiSession,
    mocker: MockerFixture,
    qtbot: QtBot,
):
    with anki_session_with_addon_data.profile_loaded():
        file_copy_path = TEST_DATA_PATH / "ankihub_debug_info_copy.zip"
        key: Optional[str] = None

        def upload_logs_mock(*args, **kwargs):
            shutil.copy(kwargs["file"], file_copy_path)

            nonlocal key
            key = kwargs["key"]

        # Mock the client.upload_logs method
        mocker.patch.object(AnkiHubClient, "upload_logs", side_effect=upload_logs_mock)

        # Start the upload in the background and wait until it is finished.
        upload_logs_and_data_in_background()

        def upload_finished():
            return key is not None

        qtbot.wait_until(upload_finished)

    try:
        # Check the contents of the zip file
        with ZipFile(file_copy_path, "r") as zip_file:
            assert "ankihub.log" in zip_file.namelist()
            assert f"{settings.profile_files_path().name}/" in zip_file.namelist()
            assert "collection.anki2" in zip_file.namelist()

        # Check the key
        assert key.startswith("ankihub_addon_debug_info_")
        assert key.endswith(".zip")
    finally:
        file_copy_path.unlink(missing_ok=True)


class TestConfigDialog:
    def test_ankihub_menu_item_exists(self, anki_session_with_addon_data: AnkiSession):
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            refresh_ankihub_menu()

            # Assert that the Config menu item exists
            config_action = next(
                child
                for child in menu_state.ankihub_menu.children()
                if isinstance(child, QAction) and child.text() == "⚙️ Config"
            )
            assert config_action is not None

    def test_open_config_dialog(self, anki_session_with_addon_data: AnkiSession, qtbot: QtBot):
        with anki_session_with_addon_data.profile_loaded():
            setup_config_dialog_manager()

            from ankihub.gui.ankiaddonconfig import ConfigManager, ConfigWindow

            # Open the config dialog (similar code to the one here):
            # https://github.com/ankipalace/ankihub_addon/blob/1c45c6e7f2075e3338b21bcf99430f9822ccc7cf/manager.py#L118
            config_dialog_manager: ConfigManager = get_config_dialog_manager()
            config_window = ConfigWindow(config_dialog_manager)
            for fn in config_dialog_manager.window_open_hook:
                fn(config_window)
            config_window.on_open()
            config_window.show()

            # Check that opening the dialog does not throw an exception
            qtbot.wait(500)


def mock_load_url_to_show_page(mocker: MockerFixture, body: str, url_substring: str = "flashcard-selector") -> None:
    """Make AnkiWebView.load_url render `body` instead of fetching the AnkiHub web app page."""
    original_load_url = aqt.webview.AnkiWebView.load_url

    def new_load_url(self, url: QUrl, *args, **kwargs):
        self = cast(AnkiWebView, self)
        # Only intercept the web app page itself - stdHtml relies on other load_url calls
        # to load the page.
        if url_substring in url.toString():
            return self.stdHtml(body)
        else:
            return original_load_url(self, url, *args, **kwargs)

    mocker.patch("aqt.webview.AnkiWebView.load_url", new=new_load_url)


def _response_with_status(status_code: int) -> Response:
    response = Response()
    response.status_code = status_code
    return response


class TestFlashCardSelector:
    @pytest.mark.sequential
    @pytest.mark.parametrize(
        "has_note_embeddings, feature_flag_active, expected_button_exists",
        [
            (True, True, True),
            (True, False, False),
            (False, True, False),
        ],
    )
    def test_flashcard_selector_button_exists_for_deck_with_note_embeddings(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        has_note_embeddings: bool,
        set_feature_flag_state: SetFeatureFlagState,
        feature_flag_active: bool,
        expected_button_exists: bool,
    ):
        set_feature_flag_state("show_flashcards_selector_button", is_active=feature_flag_active)

        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            anki_did = DeckId(1)
            install_ah_deck(
                anki_did=anki_did,
                has_note_embeddings=has_note_embeddings,
            )
            aqt.mw.deckBrowser.set_current_deck(anki_did)

            qtbot.wait(500)

            overview_web: AnkiWebView = aqt.mw.overview.web
            with qtbot.wait_callback() as callback:
                overview_web.evalWithCallback(
                    f"document.getElementById('{FLASHCARD_SELECTOR_OPEN_BUTTON_ID}') !== null",
                    callback,
                )
            callback.assert_called_with(expected_button_exists)

    def test_flashcard_selector_send_note_suspension_states_message(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
        mocker: MockerFixture,
    ):
        set_feature_flag_state("show_flashcards_selector_button", is_active=True)

        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            anki_did = DeckId(1)
            install_ah_deck(
                anki_did=anki_did,
                has_note_embeddings=True,
            )
            post_message_to_ankihub_js_mock = mocker.patch(
                "ankihub.gui.js_message_handling._post_message_to_ankihub_js",
            )
            aqt.mw.deckBrowser.set_current_deck(anki_did)

            qtbot.wait(500)

            overview_web: AnkiWebView = aqt.mw.overview.web
            with qtbot.wait_callback() as callback:
                overview_web.evalWithCallback(
                    f"document.getElementById('{FLASHCARD_SELECTOR_OPEN_BUTTON_ID}') !== null",
                    callback,
                )
            callback.assert_called_with(True)

            # # Call the pycmd
            message = f'{GET_NOTE_SUSPENSION_STATES_PYCMD} {{"noteIds": ["{uuid.UUID(int=10)}"]}}'
            overview_web.eval(f"pycmd('{message}')")

            # assert post_message_to_ankihub_js_mock.called
            qtbot.wait_until(lambda: post_message_to_ankihub_js_mock.called)
            post_message_to_ankihub_js_mock.assert_called_with(
                message={"noteSuspensionStates": {}},
                web=overview_web,
            )

    @pytest.mark.sequential
    def test_flashcard_selector_button_exists_for_subdeck_of_deck_with_note_embeddings(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
    ):
        set_feature_flag_state("show_flashcards_selector_button", is_active=True)

        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            anki_did = DeckId(1)
            deck_name = "test deck"
            install_ah_deck(
                anki_did=anki_did,
                anki_deck_name=deck_name,
                has_note_embeddings=True,
            )
            subdeck_anki_id = create_anki_deck(deck_name=f"{deck_name}::subdeck")

            aqt.mw.deckBrowser.set_current_deck(subdeck_anki_id)

            overview_web: AnkiWebView = aqt.mw.overview.web
            wait_for_js_truthy(
                qtbot,
                overview_web,
                f"document.getElementById('{FLASHCARD_SELECTOR_OPEN_BUTTON_ID}') !== null",
            )

    @pytest.mark.sequential
    def test_clicking_button_opens_flashcard_selector_dialog(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
        mocker: MockerFixture,
    ):
        set_feature_flag_state("show_flashcards_selector_button")

        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")

            anki_did = DeckId(1)
            install_ah_deck(
                anki_did=anki_did,
                has_note_embeddings=True,
            )
            aqt.mw.deckBrowser.set_current_deck(anki_did)

            qtbot.wait(500)

            mocker.patch.object(AnkiWebView, "load_url")

            mocker.patch.object(
                AnkiHubClient,
                "get_user_details",
                return_value={
                    "has_flashcard_selector_access": True,
                    "show_trial_ended_message": False,
                },
            )

            overview_web: AnkiWebView = aqt.mw.overview.web
            overview_web.eval(
                f"document.getElementById('{FLASHCARD_SELECTOR_OPEN_BUTTON_ID}').click()",
            )

            def flashcard_selector_opened():
                if FlashCardSelectorDialog.dialog is None:
                    return False

                dialog: FlashCardSelectorDialog = FlashCardSelectorDialog.dialog
                return dialog.isVisible()

            qtbot.wait_until(flashcard_selector_opened)

    @pytest.mark.sequential
    def test_clicking_button_twice_shows_existing_dialog_again(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
        mocker: MockerFixture,
    ):
        set_feature_flag_state("show_flashcards_selector_button")

        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")

            anki_did = DeckId(1)
            install_ah_deck(anki_did=anki_did, has_note_embeddings=True)
            aqt.mw.deckBrowser.set_current_deck(anki_did)

            qtbot.wait(500)

            mocker.patch.object(AnkiWebView, "load_url")

            mocker.patch.object(
                AnkiHubClient,
                "get_user_details",
                return_value={
                    "has_flashcard_selector_access": True,
                    "show_trial_ended_message": False,
                },
            )

            overview_web: AnkiWebView = aqt.mw.overview.web
            overview_web.eval(
                f"document.getElementById('{FLASHCARD_SELECTOR_OPEN_BUTTON_ID}').click()",
            )

            def flashcard_selector_opened():
                if FlashCardSelectorDialog.dialog is None:
                    return False

                dialog: FlashCardSelectorDialog = FlashCardSelectorDialog.dialog
                return dialog.isVisible()

            qtbot.wait_until(flashcard_selector_opened)

            dialog = cast(FlashCardSelectorDialog, FlashCardSelectorDialog.dialog)
            dialog.close()

            qtbot.wait_until(lambda: not FlashCardSelectorDialog.dialog.isVisible())

            overview_web.eval(
                f"document.getElementById('{FLASHCARD_SELECTOR_OPEN_BUTTON_ID}').click()",
            )

            qtbot.wait_until(flashcard_selector_opened)

            assert FlashCardSelectorDialog.dialog == dialog

    @pytest.mark.sequential
    def test_does_not_claim_trial_ended_message_if_user_has_access(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
        mocker: MockerFixture,
    ):
        """The message is one-shot, so only the path that actually displays it may claim it."""
        set_feature_flag_state("show_flashcards_selector_button")

        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")

            anki_did = DeckId(1)
            install_ah_deck(anki_did=anki_did, has_note_embeddings=True)
            aqt.mw.deckBrowser.set_current_deck(anki_did)

            qtbot.wait(500)

            mocker.patch.object(AnkiWebView, "load_url")

            mocker.patch.object(
                AnkiHubClient,
                "get_user_details",
                return_value={
                    "has_flashcard_selector_access": True,
                },
            )
            claim_mock = mocker.patch.object(AnkiHubClient, "claim_trial_ended_message")

            overview_web: AnkiWebView = aqt.mw.overview.web
            overview_web.eval(
                f"document.getElementById('{FLASHCARD_SELECTOR_OPEN_BUTTON_ID}').click()",
            )

            def flashcard_selector_opened() -> bool:
                if FlashCardSelectorDialog.dialog is None:
                    return False
                return FlashCardSelectorDialog.dialog.isVisible()

            qtbot.wait_until(flashcard_selector_opened)

            claim_mock.assert_not_called()

    def _open_upsell_dialog(
        self,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        mocker: MockerFixture,
        claim_result: Union[bool, Exception],
    ) -> Tuple[utils._Dialog, Mock, Mock]:
        """Trigger the upsell path with a mocked claim outcome.

        Returns the opened dialog, the mock for ProductMetricsClient.track and the mock for
        the claim method.
        """
        mocker.patch.object(config, "token", return_value="test_token")

        anki_did = DeckId(1)
        install_ah_deck(
            anki_did=anki_did,
            has_note_embeddings=True,
        )
        aqt.mw.deckBrowser.set_current_deck(anki_did)

        qtbot.wait(500)

        mocker.patch.object(AnkiWebView, "load_url")

        # The server no longer sends show_trial_ended_message here - it is claimed separately.
        mocker.patch.object(
            AnkiHubClient,
            "get_user_details",
            return_value={
                "has_flashcard_selector_access": False,
            },
        )

        if isinstance(claim_result, Exception):
            claim_mock = mocker.patch.object(AnkiHubClient, "claim_trial_ended_message", side_effect=claim_result)
        else:
            claim_mock = mocker.patch.object(AnkiHubClient, "claim_trial_ended_message", return_value=claim_result)

        product_metrics_client_mock = mocker.patch("ankihub.gui.flashcard_selector_dialog.ProductMetricsClient")
        track_mock = product_metrics_client_mock.return_value.track

        overview_web: AnkiWebView = aqt.mw.overview.web
        overview_web.eval(
            f"document.getElementById('{FLASHCARD_SELECTOR_OPEN_BUTTON_ID}').click()",
        )

        def upsell_dialog_opened() -> bool:
            return isinstance(aqt.mw.app.activeWindow(), utils._Dialog)

        qtbot.wait_until(upsell_dialog_opened)

        return cast(utils._Dialog, aqt.mw.app.activeWindow()), track_mock, claim_mock

    def _tracked_events(self, track_mock: Mock, event_name: str) -> List[Any]:
        return [call for call in track_mock.call_args_list if call.kwargs["event_name"] == event_name]

    @pytest.mark.sequential
    @pytest.mark.parametrize(
        "claim_result, expected_source, expects_trial_ended_title",
        [
            pytest.param(True, "trial_ended", True, id="claimed_and_owed"),
            pytest.param(False, "generic_upsell", False, id="claimed_and_not_owed"),
            pytest.param(
                # A real Response, not a Mock: the failure handler logs str(exc), and
                # AnkiHubHTTPError.__str__ reads the response body and headers.
                AnkiHubHTTPError(response=_response_with_status(500)),
                "generic_upsell",
                False,
                id="claim_failed",
            ),
        ],
    )
    def test_shows_flashcard_selector_upsell_if_no_access(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
        mocker: MockerFixture,
        claim_result: Union[bool, Exception],
        expected_source: str,
        expects_trial_ended_title: bool,
    ):
        set_feature_flag_state("show_flashcards_selector_button")

        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            open_link_mock = mocker.patch("ankihub.gui.flashcard_selector_dialog.openLink")

            dialog, track_mock, claim_mock = self._open_upsell_dialog(
                install_ah_deck=install_ah_deck,
                qtbot=qtbot,
                mocker=mocker,
                claim_result=claim_result,
            )

            claim_mock.assert_called_once()

            # A failed claim degrades to the generic copy instead of raising an error dialog.
            if expects_trial_ended_title:
                assert "Trial" in dialog.windowTitle()
            else:
                assert "Trial" not in dialog.windowTitle()
                assert "Premium" in dialog.windowTitle()

            qtbot.wait_until(lambda: bool(self._tracked_events(track_mock, "upgrade_cta_viewed")))

            viewed_properties = self._tracked_events(track_mock, "upgrade_cta_viewed")[0].kwargs["properties"]
            assert viewed_properties["source"] == expected_source
            assert viewed_properties["surface"] == "anki_addon"

            assert not self._tracked_events(track_mock, "upgrade_cta_clicked")

            learn_more_button = next(button for button in dialog.button_box.buttons() if button.text() == "Learn More")
            learn_more_button.click()

            qtbot.wait_until(lambda: bool(self._tracked_events(track_mock, "upgrade_cta_clicked")))

            clicked_properties = self._tracked_events(track_mock, "upgrade_cta_clicked")[0].kwargs["properties"]
            assert clicked_properties["source"] == expected_source
            assert clicked_properties["surface"] == "anki_addon"

            open_link_mock.assert_called_once()

    @pytest.mark.sequential
    def test_dismissing_flashcard_selector_upsell_does_not_track_a_click(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
        mocker: MockerFixture,
    ):
        set_feature_flag_state("show_flashcards_selector_button")

        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            open_link_mock = mocker.patch("ankihub.gui.flashcard_selector_dialog.openLink")

            dialog, track_mock, _ = self._open_upsell_dialog(
                install_ah_deck=install_ah_deck,
                qtbot=qtbot,
                mocker=mocker,
                claim_result=False,
            )

            qtbot.wait_until(lambda: bool(self._tracked_events(track_mock, "upgrade_cta_viewed")))

            not_now_button = next(button for button in dialog.button_box.buttons() if button.text() == "Not Now")
            not_now_button.click()

            qtbot.wait(500)

            assert not self._tracked_events(track_mock, "upgrade_cta_clicked")
            open_link_mock.assert_not_called()

    def test_with_no_auth_token(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        with anki_session_with_addon_data.profile_loaded():
            dialog = FlashCardSelectorDialog.display_for_ah_did(
                ah_did=next_deterministic_uuid(),
                parent=aqt.mw,
            )

            def auth_failure_was_handled() -> bool:
                return not dialog and AnkiHubLogin._window.isVisible()

            qtbot.wait_until(auth_failure_was_handled)

    @pytest.mark.sequential
    def test_with_auth_failing(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")

            mock_load_url_to_show_page(mocker, body="Invalid token")

            dialog = FlashCardSelectorDialog.display_for_ah_did(
                ah_did=next_deterministic_uuid(),
                parent=aqt.mw,
            )

            def auth_failure_was_handled() -> bool:
                return not dialog.isVisible() and AnkiHubLogin._window.isVisible()

            qtbot.wait_until(auth_failure_was_handled)

    def test_view_in_web_browser_button(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")

            ah_did = next_deterministic_uuid()
            dialog = FlashCardSelectorDialog.display_for_ah_did(
                ah_did=ah_did,
                parent=aqt.mw,
            )

            openLink_mock = mocker.patch("ankihub.gui.webview.openLink")

            dialog.view_in_web_browser_button.click()

            openLink_mock.assert_called_once_with(url_flashcard_selector(ah_did))
            # The dialog stays open so the user doesn't lose their search when they come back.
            assert dialog.isVisible()

    @pytest.mark.parametrize(
        "current_path, expected_path",
        [
            # The dialog's own deck, on the page it loads first.
            ("/ai/{launch_did}/flashcard-selector-embed/?is_on_anki=true", "/ai/{launch_did}/flashcard-selector/"),
            # A Search from another deck, viewed from History.
            (
                "/ai/{other_did}/smart-search-embed/42/?is_on_anki=true&launch_deck_id={launch_did}&tab=history",
                "/ai/{other_did}/smart-search/42/?tab=history",
            ),
            # Not a page the dialog maps, so it falls back to the dialog's deck.
            ("/ai/{other_did}/study-aids/", "/ai/{launch_did}/flashcard-selector"),
        ],
    )
    def test_view_in_web_browser_button_opens_the_page_being_shown(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        current_path: str,
        expected_path: str,
    ):
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")

            launch_did = next_deterministic_uuid()
            other_did = next_deterministic_uuid()
            dialog = FlashCardSelectorDialog.display_for_ah_did(ah_did=launch_did, parent=aqt.mw)

            current_url = config.app_url + current_path.format(launch_did=launch_did, other_did=other_did)
            mocker.patch.object(dialog.web, "url", return_value=QUrl(current_url))
            openLink_mock = mocker.patch("ankihub.gui.webview.openLink")

            dialog.view_in_web_browser_button.click()

            openLink_mock.assert_called_once_with(
                config.app_url + expected_path.format(launch_did=launch_did, other_did=other_did)
            )

    def test_view_in_web_browser_button_ignores_pages_on_other_sites(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")

            ah_did = next_deterministic_uuid()
            dialog = FlashCardSelectorDialog.display_for_ah_did(ah_did=ah_did, parent=aqt.mw)

            other_site_url = f"https://example.com/ai/{next_deterministic_uuid()}/smart-search-embed/42/"
            mocker.patch.object(dialog.web, "url", return_value=QUrl(other_site_url))
            openLink_mock = mocker.patch("ankihub.gui.webview.openLink")

            dialog.view_in_web_browser_button.click()

            openLink_mock.assert_called_once_with(url_flashcard_selector(ah_did))

    @pytest.mark.sequential
    def test_sync_notes_actions(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")

            fetch_and_apply_pending_notes_actions_for_deck = mocker.patch.object(
                ah_deck_updater,
                "fetch_and_apply_pending_notes_actions_for_deck",
            )

            # Mock the page so that it's loaded and we can run javascript on it
            mock_load_url_to_show_page(mocker, body="")

            ah_did = next_deterministic_uuid()
            dialog = FlashCardSelectorDialog.display_for_ah_did(
                ah_did=next_deterministic_uuid(),
                parent=aqt.mw,
            )

            kwargs = {"deckId": str(ah_did)}
            js = f"pycmd('{FLASHCARD_SELECTOR_SYNC_NOTES_ACTIONS_PYCMD} {json.dumps(kwargs)}')"
            dialog.web.eval(js)

            qtbot.wait_until(lambda: fetch_and_apply_pending_notes_actions_for_deck.called)

    @pytest.mark.sequential
    def test_dialog_is_raised_when_browser_opened_from_it_closes(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        # Regression test: closing the browser opened from the dialog activates Anki's main
        # window, burying the (non-modal) dialog behind it.
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")

            mock_load_url_to_show_page(mocker, body="")

            dialog = FlashCardSelectorDialog.display_for_ah_did(
                ah_did=next_deterministic_uuid(),
                parent=aqt.mw,
            )

            raise_mock = mocker.patch.object(dialog, "raise_")
            activate_mock = mocker.patch.object(dialog, "activateWindow")

            browser_will_show_mock = Mock()
            browser_will_show.append(browser_will_show_mock)

            dialog.web.eval(f"pycmd('{OPEN_BROWSER_PYCMD}')")
            qtbot.wait_until(lambda: browser_will_show_mock.called)

            # While the browser is still open the dialog must stay where it is -
            # it is only brought back once the browser goes away.
            assert not raise_mock.called

            browser: Browser = browser_will_show_mock.call_args[0][0]
            browser.close()

            qtbot.wait_until(lambda: raise_mock.called)
            assert activate_mock.called


class TestAnkiHubWebViewDialogEscape:
    """Escape closes the dialog only when nothing in the page consumed the key press."""

    # A page that handles Escape itself, the way an AnkiHub web app modal does.
    PAGE_CONSUMING_ESCAPE = """
        <script>
            window.addEventListener("keydown", (event) => {
                if (event.key === "Escape") {
                    event.preventDefault();
                }
            });
        </script>
    """

    @pytest.mark.sequential
    def test_escape_closes_dialog_when_page_does_not_consume_it(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")
            mock_load_url_to_show_page(mocker, body="")

            dialog = FlashCardSelectorDialog.display_for_ah_did(
                ah_did=next_deterministic_uuid(),
                parent=aqt.mw,
            )
            self._wait_until_escape_handler_installed(dialog, qtbot)

            self._press_escape(dialog)

            qtbot.wait_until(lambda: not dialog.isVisible())

    @pytest.mark.sequential
    def test_escape_does_not_close_dialog_when_page_consumes_it(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")
            mock_load_url_to_show_page(mocker, body=self.PAGE_CONSUMING_ESCAPE)

            dialog = FlashCardSelectorDialog.display_for_ah_did(
                ah_did=next_deterministic_uuid(),
                parent=aqt.mw,
            )
            self._wait_until_escape_handler_installed(dialog, qtbot)

            self._press_escape(dialog)

            # Give the deferred check and the resulting pycmd round trip time to happen.
            qtbot.wait(1000)
            assert dialog.isVisible()

    @pytest.mark.sequential
    def test_escape_pycmd_closes_dialog(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")
            mock_load_url_to_show_page(mocker, body="")

            dialog = FlashCardSelectorDialog.display_for_ah_did(
                ah_did=next_deterministic_uuid(),
                parent=aqt.mw,
            )

            dialog.web.eval(f"pycmd('{WEBVIEW_DIALOG_ESCAPE_PYCMD}')")

            qtbot.wait_until(lambda: not dialog.isVisible())

    @pytest.mark.sequential
    def test_ankis_own_escape_close_path_is_disabled(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        # Fails loudly if a future Anki bump reworks onEsc(), instead of silently restoring the
        # old close-everything behaviour.
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")
            mock_load_url_to_show_page(mocker, body="")

            dialog = FlashCardSelectorDialog.display_for_ah_did(
                ah_did=next_deterministic_uuid(),
                parent=aqt.mw,
            )

            assert isinstance(dialog.web, AnkiHubWebView)

            dialog.web.onEsc()

            qtbot.wait(500)
            assert dialog.isVisible()

    @pytest.mark.sequential
    def test_escape_handler_is_installed_once_when_dialog_is_displayed_again(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        # Displaying the dialog again connects another loadFinished handler, so the snippet is
        # evaluated more than once per page. It must not stack listeners and close twice.
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")
            mock_load_url_to_show_page(mocker, body="")

            ah_did = next_deterministic_uuid()
            dialog = FlashCardSelectorDialog.display_for_ah_did(ah_did=ah_did, parent=aqt.mw)
            self._wait_until_escape_handler_installed(dialog, qtbot)

            assert FlashCardSelectorDialog.display_for_ah_did(ah_did=ah_did, parent=aqt.mw) is dialog
            self._wait_until_escape_handler_installed(dialog, qtbot)

            close_mock = mocker.patch.object(dialog, "close")

            self._press_escape(dialog)

            qtbot.wait_until(lambda: close_mock.called)
            qtbot.wait(500)
            assert close_mock.call_count == 1

    @pytest.mark.sequential
    @pytest.mark.parametrize(
        "page_consumes_escape, expected_still_visible",
        [
            (False, False),
            (True, True),
        ],
    )
    def test_escape_in_chatbot_dialog(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        page_consumes_escape: bool,
        expected_still_visible: bool,
    ):
        # The chatbot dialog is application-modal and has no footer, so it is built along a
        # different path than the flashcard selector.
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "token", return_value="test_token")
            mock_load_url_to_show_page(
                mocker,
                body=self.PAGE_CONSUMING_ESCAPE if page_consumes_escape else "",
                url_substring="/ai/chatbot/",
            )

            dialog = ChatbotDialog.display_for_ah_nid(ah_nid=next_deterministic_uuid(), parent=aqt.mw)
            assert dialog is not None
            self._wait_until_escape_handler_installed(dialog, qtbot)

            self._press_escape(dialog)

            if expected_still_visible:
                qtbot.wait(1000)
                assert dialog.isVisible()
            else:
                qtbot.wait_until(lambda: not dialog.isVisible())

    def _press_escape(self, dialog: AnkiHubWebViewDialog) -> None:
        """Dispatch an Escape keydown in the page, the way a real key press arrives."""
        dialog.web.eval(
            """
            document.dispatchEvent(
                new KeyboardEvent("keydown", {key: "Escape", bubbles: true, cancelable: true})
            );
            """
        )

    def _wait_until_escape_handler_installed(self, dialog: AnkiHubWebViewDialog, qtbot: QtBot) -> None:
        results: List[Any] = []

        def handler_installed() -> bool:
            dialog.web.evalWithCallback("window.ankihubEscapeHandlerInstalled === true", results.append)
            return bool(results) and bool(results[-1])

        qtbot.wait_until(handler_installed)


@pytest.mark.qt_no_exception_capture
def test_delete_ankihub_private_config_on_deckBrowser__delete_option(
    anki_session_with_addon_data: AnkiSession,
    install_sample_ah_deck: InstallSampleAHDeck,
    qtbot: QtBot,
    mocker: MockerFixture,
):
    entry_point.run()

    anki_session = anki_session_with_addon_data
    with anki_session.profile_loaded():
        mw = anki_session.mw

        anki_deck_id, ah_did = install_sample_ah_deck()
        mw.deckBrowser.refresh()
        qtbot.wait(500)

        mids = ankihub_db.note_types_for_ankihub_deck(ah_did)
        deck_uuid = config.get_deck_uuid_by_did(anki_deck_id)

        assert len(mids) == 2
        assert mw.col.decks.count() == 2
        assert deck_uuid

        mocker.patch("ankihub.gui.deckbrowser.ask_user", return_value=True)

        unsubscribe_from_deck_mock = mocker.patch.object(AnkiHubClient, "unsubscribe_from_deck")
        mw.deckBrowser._delete(anki_deck_id)
        unsubscribe_from_deck_mock.assert_called_once()

        # Assert that the deck was removed from the private config
        deck_uuid = config.get_deck_uuid_by_did(anki_deck_id)
        assert deck_uuid is None

        # Assert that the note type modifications were undone
        assert all(not note_type_contains_field(mw.col.models.get(mid)) for mid in mids)
        assert all(not re.search(ANKIHUB_SNIPPET_RE, mw.col.models.get(mid)["tmpls"][0]["afmt"]) for mid in mids)

        # Assert that the deck was removed from the AnkiHub database
        mids = ankihub_db.note_types_for_ankihub_deck(ah_did)
        assert len(mids) == 0

        nids = ankihub_db.anki_nids_for_ankihub_deck(ah_did)
        assert len(nids) == 0

        # Assert that the deck gets removed from the Anki database
        qtbot.wait_until(lambda: mw.col.decks.count() == 1)


def test_not_delete_ankihub_private_config_on_deckBrowser__delete_option(
    anki_session_with_addon_data: AnkiSession,
    install_sample_ah_deck: InstallSampleAHDeck,
    qtbot: QtBot,
    mocker: MockerFixture,
):
    entry_point.run()

    anki_session = anki_session_with_addon_data
    with anki_session.profile_loaded():
        mw = anki_session.mw

        anki_deck_id, _ = install_sample_ah_deck()
        mw.deckBrowser.refresh()
        qtbot.wait(500)

        deck_uuid = config.get_deck_uuid_by_did(anki_deck_id)

        assert mw.col.decks.count() == 2
        assert deck_uuid

        mocker.patch("ankihub.gui.deckbrowser.ask_user", return_value=False)

        mw.deckBrowser._delete(anki_deck_id)

        # Assert that the deck was not removed from the private config
        deck_uuid = config.get_deck_uuid_by_did(anki_deck_id)
        assert deck_uuid is not None

        # Assert that the deck gets removed from the Anki database
        qtbot.wait_until(lambda: mw.col.decks.count() == 1)


@pytest.mark.qt_no_exception_capture
class TestAHDBCheck:
    def test_with_nothing_missing(self, qtbot: QtBot, mocker: MockerFixture):
        with qtbot.wait_callback() as callback:
            check_ankihub_db(on_success=callback)

    @pytest.mark.parametrize(
        "user_confirms, deck_exists_on_ankihub",
        [
            (True, True),
            (True, False),
            (False, True),
            (False, False),
        ],
    )
    def test_with_deck_missing_from_config(
        self,
        anki_session_with_addon_data: AnkiSession,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        import_ah_note: ImportAHNote,
        mock_download_and_install_deck_dependencies: MockDownloadAndInstallDeckDependencies,
        ankihub_basic_note_type: NotetypeDict,
        mocker: MockerFixture,
        qtbot: QtBot,
        user_confirms: bool,
        deck_exists_on_ankihub: bool,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Install a deck (side effect of importing note)
            ah_did = next_deterministic_uuid()
            import_ah_note(ah_did=ah_did)

            # Remove deck from config
            config.remove_deck_and_its_extensions(ah_did)

            # Mock dependencies for downloading and installing deck
            deck = DeckFactory.create(ah_did=ah_did)
            notes_data = [NoteInfoFactory.create(mid=ankihub_basic_note_type["id"])]
            mocks = mock_download_and_install_deck_dependencies(deck, notes_data, ankihub_basic_note_type)

            # Mock get_deck_by_id to return 404 if deck_exists_on_ankihub==False
            if not deck_exists_on_ankihub:

                def raise_404(*args, **kwargs) -> None:
                    response_404 = Response()
                    response_404.status_code = 404
                    raise AnkiHubHTTPError(response=response_404)

                mocker.patch.object(
                    AnkiHubClient,
                    "get_deck_by_id",
                    side_effect=raise_404,
                )

            # Mock ask_user function
            mocker.patch.object(ah_db_check, "ask_user", return_value=user_confirms)

            # Run the db check
            with qtbot.wait_callback() as callback:
                check_ankihub_db(on_success=callback)

            if user_confirms and deck_exists_on_ankihub:
                # The deck was downloaded and installed, is now also in config
                assert mocks["get_deck_by_id"].call_count == 1
                assert config.deck_ids() == [ah_did]
            elif user_confirms and not deck_exists_on_ankihub:
                # The deck could't be installed because it doesn't exist, was uninstalled completely
                assert ankihub_db.ankihub_dids() == []
            else:
                # User didn't confirm, nothing to do
                assert mocks["get_deck_by_id"].call_count == 0


@pytest.fixture
def mock_using_qt5_to_return_false(mocker: MockerFixture):
    """Mock the using_qt5 function to return False."""
    mocker.patch("ankihub.gui.reviewer.using_qt5", return_value=False)


# The mock_using_qt5_to_return_false fixture is used to test the AnkiHub AI feature on Qt5,
# even though the feature is disabled on Qt5. (In CI we are only running test on Qt5.)
@pytest.mark.usefixtures("mock_using_qt5_to_return_false")
class TestAnkiHubAIInReviewer:
    @pytest.mark.sequential
    @pytest.mark.parametrize(
        "feature_flag_active, has_note_embeddings, expected_button_visible",
        [
            # The feature is only available for decks with note embeddings and only if the feature flag is active
            (True, True, True),
            (True, False, False),
            (False, True, False),
        ],
    )
    def test_ankihub_ai_button(
        self,
        anki_session_with_addon_data: AnkiSession,
        import_ah_note: ImportAHNote,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
        feature_flag_active: bool,
        has_note_embeddings: bool,
        expected_button_visible: bool,
    ):
        set_feature_flag_state("chatbot", feature_flag_active)

        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            self._setup_token_and_app_url()

            self._setup_note_for_review(
                install_ah_deck=install_ah_deck,
                import_ah_note=import_ah_note,
                has_note_embeddings=has_note_embeddings,
            )

            aqt.mw.reviewer.show()
            reviewer = aqt.mw.reviewer
            qtbot.wait(300)

            assert reviewer.ah_sidebar  # type: ignore[attr-defined]
            assert not self._ankihub_ai_is_visible()

            assert self._ankihub_ai_button_visible(qtbot) == expected_button_visible
            if not expected_button_visible:
                return

            self._click_ankihub_ai_button()
            qtbot.wait(500)

            assert self._ankihub_ai_is_visible()

    @pytest.mark.sequential
    def test_login_dialog_is_opened_when_invalidateSessionAndPromptToLogin_called(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
        set_feature_flag_state: SetFeatureFlagState,
    ):
        set_feature_flag_state("chatbot", True)
        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            self._setup_note_for_review(
                install_ah_deck,
                import_ah_note,
                has_note_embeddings=True,
            )

            aqt.mw.reviewer.show()

            # Clear token to simulate not logged in user
            config.save_token("")

            display_login_mock = mocker.patch("ankihub.gui.reviewer.AnkiHubLogin.display_login")
            self._click_ankihub_ai_button()
            qtbot.wait_until(lambda: display_login_mock.called)

    @pytest.mark.sequential
    @pytest.mark.parametrize(
        "message, expected_ah_nids",
        [
            (OPEN_BROWSER_PYCMD, []),
            (f'{OPEN_BROWSER_PYCMD} {{"noteIds": []}}', []),
            (
                f'{OPEN_BROWSER_PYCMD} {{"noteIds": ["{uuid.UUID(int=1)}", "{uuid.UUID(int=2)}"]}}',
                [uuid.UUID(int=1), uuid.UUID(int=2)],
            ),
        ],
    )
    def test_open_browser_pycmd(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        import_ah_note: ImportAHNote,
        message: str,
        expected_ah_nids: List[uuid.UUID],
    ):
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            for ah_note_id_int in range(1, 4):
                ah_nid = uuid.UUID(int=ah_note_id_int)
                import_ah_note(ah_nid=ah_nid)

            browser_will_show_mock = Mock()
            browser_will_show.append(browser_will_show_mock)

            browser_did_search_mock = Mock()
            browser_did_search.append(browser_did_search_mock)

            aqt.mw.reviewer.web.eval(f"pycmd('{message}')")

            qtbot.wait_until(lambda: browser_will_show_mock.called)

            if expected_ah_nids:
                qtbot.wait_until(lambda: browser_did_search_mock.called)

                search_context: SearchContext = browser_did_search_mock.call_args[0][0]
                cids = cast(List[CardId], search_context.ids)
                anki_nids = [aqt.mw.col.get_card(cid).nid for cid in cids]
                expected_anki_nids = ankihub_db.ankihub_nids_to_anki_nids(expected_ah_nids).values()
                assert set(anki_nids) == set(expected_anki_nids)

    @pytest.mark.sequential
    @pytest.mark.parametrize(
        "message, operation_name, expected_ah_nids",
        [
            (
                f'{SUSPEND_NOTES_PYCMD} {{"noteIds": ["{uuid.UUID(int=1)}", "{uuid.UUID(int=2)}"]}}',
                "suspend_cards",
                [uuid.UUID(int=1), uuid.UUID(int=2)],
            ),
            (
                f'{UNSUSPEND_NOTES_PYCMD} {{"noteIds": ["{uuid.UUID(int=1)}", "{uuid.UUID(int=2)}"]}}',
                "unsuspend_cards",
                [uuid.UUID(int=1), uuid.UUID(int=2)],
            ),
        ],
    )
    def test_suspend_notes_or_unsuspend_notes_pycmd(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        import_ah_note: ImportAHNote,
        message: str,
        mocker: MockerFixture,
        operation_name: str,
        expected_ah_nids: List[uuid.UUID],
    ):
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            for ah_note_id_int in range(1, 4):
                ah_nid = uuid.UUID(int=ah_note_id_int)
                import_ah_note(ah_nid=ah_nid)

            operation_mock = mocker.patch(f"ankihub.gui.operations.scheduling.{operation_name}")

            aqt.mw.reviewer.web.eval(f"pycmd('{message}')")

            qtbot.wait_until(lambda: operation_mock.called)

            cids: List[CardId] = operation_mock.call_args.kwargs["card_ids"]
            anki_nids = [aqt.mw.col.get_card(cid).nid for cid in cids]
            expected_anki_nids = ankihub_db.ankihub_nids_to_anki_nids(expected_ah_nids).values()
            assert set(anki_nids) == set(expected_anki_nids)

    @pytest.mark.sequential
    @pytest.mark.parametrize(
        "message, suspended_ah_nids, expected_note_suspension_states",
        [
            (
                f'{GET_NOTE_SUSPENSION_STATES_PYCMD} {{"noteIds": ["{uuid.UUID(int=1)}", "{uuid.UUID(int=2)}"]}}',
                [uuid.UUID(int=1)],
                {
                    f"{uuid.UUID(int=1)}": True,
                    f"{uuid.UUID(int=2)}": False,
                },
            ),
            # Test with AnkiHub note ids that don't exist
            (
                f'{GET_NOTE_SUSPENSION_STATES_PYCMD} {{"noteIds": ["{uuid.UUID(int=10)}", "{uuid.UUID(int=11)}"]}}',
                [],
                {},
            ),
        ],
    )
    def test_get_note_suspension_states_pycmd(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        mocker: MockerFixture,
        message: str,
        suspended_ah_nids: List[uuid.UUID],
        expected_note_suspension_states: Dict[str, bool],
    ):
        entry_point.run()
        with anki_session_with_addon_data.profile_loaded():
            # Setup notes
            for ah_note_id_int in range(1, 3):
                ah_nid = uuid.UUID(int=ah_note_id_int)
                import_ah_note(ah_nid=ah_nid)

            self._setup_note_for_review(
                install_ah_deck,
                import_ah_note,
                has_note_embeddings=True,
            )

            # Suspend selected notes
            self._suspend_notes_by_ah_nids(suspended_ah_nids)

            original_post_message_to_ankihub_js = _post_message_to_ankihub_js
            post_message_to_ankihub_js_mock = mocker.patch(
                "ankihub.gui.js_message_handling._post_message_to_ankihub_js",
                side_effect=original_post_message_to_ankihub_js,
            )

            reviewer = aqt.mw.reviewer
            reviewer.show()
            qtbot.wait(500)
            assert reviewer.ah_sidebar  # type: ignore[attr-defined]

            original_eval = reviewer.ah_sidebar.content_webview.eval  # type: ignore[attr-defined]
            eval_mock = mocker.patch.object(reviewer.ah_sidebar.content_webview, "eval")  # type: ignore[attr-defined]

            # # Call the pycmd
            original_eval(f"pycmd('{message}')")
            qtbot.wait_until(lambda: eval_mock.called and "noteSuspensionStates" in eval_mock.call_args[0][0])

            # Assert that the correct result was sent
            assert post_message_to_ankihub_js_mock.called
            note_suspension_states = post_message_to_ankihub_js_mock.call_args.kwargs["message"]
            assert note_suspension_states == {"noteSuspensionStates": expected_note_suspension_states}

    def _suspend_notes_by_ah_nids(self, ah_nids: List[uuid.UUID]):
        """Suspend all cards of the given notes for the given AnkiHub note ids."""
        for ah_nid in ah_nids:
            anki_nid = ankihub_db.anki_nid_for_ankihub_nid(ah_nid)
            note = aqt.mw.col.get_note(NoteId(anki_nid))
            cards = []
            for card in note.cards():
                card.queue = QUEUE_TYPE_SUSPENDED
                cards.append(card)
            aqt.mw.col.update_cards(cards)

    def _setup_token_and_app_url(self) -> None:
        config.save_token("test_token")

        # Prevent JS from making requests to the webapp
        config.app_url = "http://localhost:3000"

    def _setup_note_for_review(
        self,
        install_ah_deck: InstallAHDeck,
        import_ah_note: ImportAHNote,
        has_note_embeddings: bool = False,
    ) -> None:
        ah_did = uuid.uuid4()
        install_ah_deck(ah_did=ah_did, has_note_embeddings=has_note_embeddings)

        # Changes the deck setting so that there are unsuspend cards ready for review
        config.set_suspend_new_cards_of_new_notes(ankihub_did=ah_did, suspend=False)
        deck_config = config.deck_config(ah_did)
        import_ah_note(
            ah_did=ah_did,
            anki_did=deck_config.anki_id,
        )
        aqt.mw.col.decks.set_current(deck_config.anki_id)

    def _ankihub_ai_is_visible(self):
        return aqt.mw.reviewer.ah_sidebar.is_sidebar_open()  # type: ignore[attr-defined]

    def _ankihub_ai_button_visible(self, qtbot) -> bool:
        with qtbot.wait_callback() as callback:
            aqt.mw.reviewer.web.evalWithCallback(
                "document.getElementById('ankihub-chatbot-button-container').style.display !== 'none'",
                callback,
            )
        return bool(callback.args[0])

    def _click_ankihub_ai_button(self) -> None:
        aqt.mw.reviewer.web.eval("document.getElementById('ankihub-chatbot-button').click()")


class TestMaybeSendDailyReviewSummaries:
    @fixture
    def initialize_review_data(self, anki_session_with_addon_data: AnkiSession, add_anki_note: AddAnkiNote):
        # Add reviews for today and the last 5 days
        with anki_session_with_addon_data.profile_loaded():
            review_dates = [date.today() - timedelta(days=delta_days) for delta_days in range(6)]
            note = add_anki_note()
            for review_date in review_dates:
                record_review_for_anki_nid(
                    anki_nid=note.id,
                    date_time=datetime.combine(review_date, datetime.min.time()),
                )

    @pytest.mark.parametrize(
        "last_sent_summary_day_delta, expected_summary_day_deltas, expected_new_last_sent_summary_day_delta",
        [
            # Summaries are sent for days after_last_sent_summary_date.
            # We have a DELAY_FOR_SENDING_DAILY_REVIEW_SUMMARIES of 3, so days with a day_delta < 3 are not sent.
            (5, [4, 3], 3),
            (4, [3], 3),
            (3, [], 3),
        ],
    )
    def test_review_summaries_are_sent_for_correct_dates(
        self,
        initialize_review_data: None,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
        last_sent_summary_day_delta: int,
        expected_summary_day_deltas: List[int],
        expected_new_last_sent_summary_day_delta: int,
    ):
        set_feature_flag_state("daily_card_review_summary", True)

        mocker.patch("ankihub.settings.DELAY_FOR_SENDING_DAILY_REVIEW_SUMMARIES", 3)  # type: ignore

        send_daily_card_review_summaries_mock = mocker.patch.object(AnkiHubClient, "send_daily_card_review_summaries")

        with anki_session_with_addon_data.profile_loaded():
            config.save_last_sent_summary_date(date.today() - timedelta(days=last_sent_summary_day_delta))

            on_send_daily_reviews_done_spy = mocker.spy(ankihub_sync, "_on_send_daily_review_summaries_done")

            # Run the function
            ankihub_sync._maybe_send_daily_review_summaries()

            if not expected_summary_day_deltas:
                qtbot.wait(300)
                send_daily_card_review_summaries_mock.assert_not_called()
                assert config.get_last_sent_summary_date() == date.today() - timedelta(
                    days=expected_new_last_sent_summary_day_delta
                )
                return

            qtbot.wait_until(lambda: on_send_daily_reviews_done_spy.called)

            send_daily_card_review_summaries_mock.assert_called_once()
            assert config.get_last_sent_summary_date() == date.today() - timedelta(
                days=expected_new_last_sent_summary_day_delta
            )

            # Assert the client method was called with the correct review summaries.
            # Summaries should be only sent for the dates that are:
            # - > the last sent summary date
            # - <= date.today() - deltatime(days=DELAY_FOR_SENDING_DAILY_REVIEW_SUMMARIES)
            review_summaries = send_daily_card_review_summaries_mock.call_args[0][0]

            assert len(review_summaries) == len(expected_summary_day_deltas)
            assert all(
                review_summary.review_session_date == date.today() - timedelta(days=delta_days)
                for review_summary, delta_days in zip(review_summaries, expected_summary_day_deltas)
            )

    def test_reschedules_are_ignored(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
        add_anki_note: AddAnkiNote,
    ):
        set_feature_flag_state("daily_card_review_summary", True)

        mocker.patch("ankihub.settings.DELAY_FOR_SENDING_DAILY_REVIEW_SUMMARIES", 1)  # type: ignore

        send_daily_card_review_summaries_mock = mocker.patch.object(AnkiHubClient, "send_daily_card_review_summaries")

        revlog_types = [
            REVLOG_LRN,
            REVLOG_RESCHED,
            REVLOG_REV,
            REVLOG_RELRN,
            REVLOG_CRAM,
        ]

        with anki_session_with_addon_data.profile_loaded():
            last_sent_summary_date = date.today() - timedelta(days=10)
            config.save_last_sent_summary_date(last_sent_summary_date)

            # Add revlog entry for each revlog type.
            # Each entry is for a different day so that they can be identified later on in the test.
            dates = [last_sent_summary_date + timedelta(days=i) for i in range(1, len(revlog_types) + 1)]
            revlog_type_to_date = {revlog_type: date_ for revlog_type, date_ in zip(revlog_types, dates)}
            for revlog_type, date_ in revlog_type_to_date.items():
                note = add_anki_note()
                record_review_for_anki_nid(
                    anki_nid=note.id,
                    date_time=datetime.combine(date_, datetime.min.time()),
                    revlog_type=revlog_type,
                )

            ankihub_sync._maybe_send_daily_review_summaries()

            qtbot.wait_until(send_daily_card_review_summaries_mock.assert_called_once)

            # Assert the client method was called with the correct review summaries.
            # There should be a review summary for every day, except for the reschedule entry.
            # because reschedules are ignored.
            review_summaries = send_daily_card_review_summaries_mock.call_args[0][0]
            assert len(review_summaries) == len(revlog_types) - 1

            dates_from_summaries = [summary.review_session_date for summary in review_summaries]
            expected_dates = [
                date_ for revlog_type, date_ in revlog_type_to_date.items() if revlog_type != REVLOG_RESCHED
            ]
            assert dates_from_summaries == expected_dates


@pytest.mark.sequential
def test_terms_agreement_not_accepted_with_reviewer_sidebar_instance(
    anki_session_with_addon_data: AnkiSession,
    qtbot: QtBot,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
    mocker: MockerFixture,
    requests_mock: requests_mock.Mocker,
):
    entry_point.run()
    message = TERMS_AGREEMENT_NOT_ACCEPTED
    requests_mock.get(
        "https://app.ankihub.net/api/users/me",
        json={
            "has_flashcard_selector_access": True,
            "has_reviewer_extension_access": True,
        },
    )
    with anki_session_with_addon_data.profile_loaded():
        anki_did: DeckId = DeckId(1)
        ah_did = install_ah_deck(anki_did=anki_did)
        import_ah_note(ah_did=ah_did, anki_did=anki_did)
        aqt.mw.col.decks.set_current(anki_did)
        terms_dialog_mock = mocker.patch("ankihub.gui.js_message_handling.TermsAndConditionsDialog")
        aqt.mw.reviewer.show()
        reviewer_sidebar_mock = mocker.patch("ankihub.gui.reviewer.reviewer_sidebar")

        aqt.mw.reviewer.web.eval(f"pycmd('{message}')")

        qtbot.wait_until(lambda: terms_dialog_mock.display.called)
        terms_dialog_mock.display.assert_called_once_with(parent=aqt.mw)
        reviewer_sidebar_mock.set_needs_to_accept_terms.assert_called_once_with(True)
        reviewer_sidebar_mock.close_sidebar.assert_called_once()


@pytest.mark.sequential
@pytest.mark.parametrize(
    "use_search_string, use_note_ids, tag_name",
    [
        # Test with search string only
        (True, False, "test-tag"),
        # Test with note IDs only
        (False, True, "exam-tag"),
        # Test with both (noteIds should take precedence)
        (True, True, "priority-tag"),
    ],
)
def test_add_to_block_exam_subdeck_pycmd(
    anki_session_with_addon_data: AnkiSession,
    qtbot: QtBot,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
    mocker: MockerFixture,
    use_search_string: bool,
    use_note_ids: bool,
    tag_name: str,
):
    """Test ADD_TO_BLOCK_EXAM_SUBDECK message handling with actual notes."""
    entry_point.run()
    with anki_session_with_addon_data.profile_loaded():
        ah_did = install_ah_deck()

        # Create notes with AnkiHub IDs and tags
        created_notes = []
        created_ah_nids = []

        for i in range(3):
            note_info = import_ah_note(ah_did=ah_did)
            anki_note = aqt.mw.col.get_note(NoteId(note_info.anki_nid))

            # Add tag to the note
            anki_note.tags = [tag_name, f"note-{i}"]
            anki_note.flush()

            created_notes.append(anki_note)
            created_ah_nids.append(note_info.ah_nid)

        dialog_mock = mocker.patch("ankihub.gui.js_message_handling.BlockExamSubdeckDialog")
        post_msg_mock = mocker.patch("ankihub.gui.js_message_handling._post_message_to_ankihub_js")

        # Build message based on test scenario
        message_data: dict[str, Any] = {"deckId": str(ah_did)}

        if use_search_string:
            search_string = f"tag:{tag_name}"
            message_data["searchString"] = search_string

        if use_note_ids:
            # Use first two notes for note IDs test
            note_ids_to_use = created_ah_nids[:2]
            message_data["noteIds"] = [str(nid) for nid in note_ids_to_use]

        message = f"{ADD_TO_BLOCK_EXAM_SUBDECK} {json.dumps(message_data)}"

        aqt.mw.web.eval(f"pycmd('{message}')")

        qtbot.wait_until(lambda: dialog_mock.call_count > 0, timeout=1000)

        call_args = dialog_mock.call_args
        deck_config = config.deck_config(ah_did)
        assert call_args[1]["root_deck_id"] == deck_config.anki_id
        assert call_args[1]["parent"] == aqt.mw

        # Verify the correct notes are selected based on the scenario
        actual_anki_note_ids = set(call_args[1]["note_ids"])

        if use_note_ids:
            # When note IDs are provided, they should take precedence
            expected_note_ids_to_use = created_ah_nids[:2]  # First two notes
            expected_anki_nids = set(ankihub_db.ankihub_nids_to_anki_nids(expected_note_ids_to_use).values())
            assert actual_anki_note_ids == expected_anki_nids
        elif use_search_string:
            # When only search string is provided, find notes matching the search
            search_string = f"tag:{tag_name}"
            expected_anki_nids_from_search = set(aqt.mw.col.find_notes(search_string))
            assert actual_anki_note_ids == expected_anki_nids_from_search
            # Should include all 3 notes since they all have the tag
            assert len(actual_anki_note_ids) == 3

        dialog_mock.return_value.show.assert_called_once()

        # Simulate dialog finished with add_succeeded=True to verify postMessage payload
        dialog_instance = dialog_mock.return_value
        dialog_instance.add_succeeded = True
        assert dialog_instance.finished.connect.called
        callback = dialog_instance.finished.connect.call_args[0][0]
        callback(1)  # QDialog.Accepted
        post_msg_mock.assert_called_once()
        message_arg = post_msg_mock.call_args.args[0]
        assert message_arg["blockExamSubdeckResult"]["status"] == "added"


@pytest.mark.sequential
def test_terms_agreement_not_accepted_with_flashcard_selector_dialog_instance(
    anki_session_with_addon_data: AnkiSession,
    qtbot: QtBot,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
    mocker: MockerFixture,
    requests_mock: requests_mock.Mocker,
):
    entry_point.run()
    message = TERMS_AGREEMENT_NOT_ACCEPTED
    requests_mock.get(
        "https://app.ankihub.net/api/users/me",
        json={
            "has_flashcard_selector_access": True,
            "has_reviewer_extension_access": True,
        },
    )
    with anki_session_with_addon_data.profile_loaded():
        anki_did: DeckId = DeckId(1)
        ah_did = install_ah_deck(anki_did=anki_did)
        import_ah_note(ah_did=ah_did, anki_did=anki_did)
        aqt.mw.col.decks.set_current(anki_did)
        terms_dialog_mock = mocker.patch("ankihub.gui.js_message_handling.TermsAndConditionsDialog")
        aqt.mw.reviewer.show()
        flashcard_selector_dialog_mock = mocker.patch(
            "ankihub.gui.flashcard_selector_dialog.FlashCardSelectorDialog.dialog"
        )

        aqt.mw.reviewer.web.eval(f"pycmd('{message}')")

        qtbot.wait_until(lambda: terms_dialog_mock.display.called)
        terms_dialog_mock.display.assert_called_once_with(parent=aqt.mw)
        flashcard_selector_dialog_mock.close.assert_called_once()


def test_terms_agreement_accepted(
    anki_session_with_addon_data: AnkiSession,
    qtbot: QtBot,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
    mocker: MockerFixture,
    requests_mock: requests_mock.Mocker,
):
    entry_point.run()
    message = TERMS_AGREEMENT_ACCEPTED
    requests_mock.get(
        "https://app.ankihub.net/api/users/me",
        json={
            "has_flashcard_selector_access": True,
            "has_reviewer_extension_access": True,
        },
    )
    with anki_session_with_addon_data.profile_loaded():
        anki_did: DeckId = DeckId(1)
        ah_did = install_ah_deck(anki_did=anki_did)
        import_ah_note(ah_did=ah_did, anki_did=anki_did)
        aqt.mw.col.decks.set_current(anki_did)

        aqt.mw.reviewer.show()
        terms_dialog_mock = mocker.patch("ankihub.gui.js_message_handling.TermsAndConditionsDialog")
        reviewer_sidebar_mock = mocker.patch("ankihub.gui.reviewer.reviewer_sidebar")

        aqt.mw.reviewer.web.eval(f"pycmd('{message}')")

        qtbot.wait_until(lambda: terms_dialog_mock.hide.called)
        terms_dialog_mock.hide.assert_called_once()
        reviewer_sidebar_mock.set_needs_to_accept_terms.assert_called_once_with(False)
        reviewer_sidebar_mock.access_last_accessed_url.assert_called_once()


def test_update_note_type_templates_and_styles(
    anki_session_with_addon_data: AnkiSession,
    install_sample_ah_deck: InstallSampleAHDeck,
    requests_mock: Mocker,
):
    with anki_session_with_addon_data.profile_loaded():
        _, ah_did = install_sample_ah_deck()
        note_type_id = ankihub_db.note_types_for_ankihub_deck(ah_did)[0]
        note_type = aqt.mw.col.models.get(note_type_id)
        css_data = ".new_css{ }"
        tmpls_data = tmpls_data = [{"name": "template 1", "qfmt": "{{Front}}", "afmt": "{{Back}}"}]
        aqt.mw.col.models.update_dict(note_type)
        expected_data = {**note_type, "css": css_data, "tmpls": tmpls_data}

        requests_mock.patch(
            f"{config.api_url}/decks/{ah_did}/note-types/{note_type['id']}/",
            status_code=200,
            json=_to_ankihub_note_type(expected_data),
        )

        db_note_type = update_note_type_templates_and_styles(
            ah_did, {**note_type, "css": css_data, "tmpls": tmpls_data}
        )
        assert ankihub_db.note_type_dict(note_type_id).get("tmpls") == db_note_type.get("tmpls")
        assert ankihub_db.note_type_dict(note_type_id).get("css") == db_note_type.get("css")


class TestBringToFront:
    def test_raises_and_activates_the_widget(self, anki_session_with_addon_data: AnkiSession):
        with anki_session_with_addon_data.profile_loaded():
            widget = QWidget()
            raise_mock = Mock()
            activate_mock = Mock()
            widget.raise_ = raise_mock  # type: ignore[method-assign]
            widget.activateWindow = activate_mock  # type: ignore[method-assign]

            bring_to_front(widget)

            assert raise_mock.called
            assert activate_mock.called

    def test_deleted_widget_is_ignored(self, anki_session_with_addon_data: AnkiSession):
        # Callers fire this from signals (e.g. the browser being destroyed), by which point
        # the widget may already be gone - touching it then would raise RuntimeError.
        with anki_session_with_addon_data.profile_loaded():
            widget = QWidget()
            sip.delete(widget)
            assert sip.isdeleted(widget)

            bring_to_front(widget)  # must not raise


class TestSheetFilePickerWebPage:
    # NOTE: the underlying bug is a macOS-only focus steal (dismissing the picker buries the
    # dialog behind Anki's main window). That is a visual/window-manager behavior with no
    # automated seam, so these tests lock in the *mechanism* that fixes it - the picker being a
    # window-modal sheet parented to the dialog - plus the chooseFiles() return-value contract.
    def _open_dialog(
        self,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ) -> FlashCardSelectorDialog:
        mocker.patch.object(config, "token", return_value="test_token")
        mocker.patch.object(AnkiWebView, "load_url")
        return FlashCardSelectorDialog.display_for_ah_did(ah_did=next_deterministic_uuid(), parent=aqt.mw)

    def test_dialog_uses_the_sheet_file_picker_page(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        with anki_session_with_addon_data.profile_loaded():
            dialog = self._open_dialog(mocker, next_deterministic_uuid)
            assert isinstance(dialog.web.page(), SheetFilePickerWebPage)

    def test_choose_files_opens_window_modal_sheet_and_returns_selection(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        with anki_session_with_addon_data.profile_loaded():
            dialog = self._open_dialog(mocker, next_deterministic_uuid)
            page = dialog.web.page()

            picker = mocker.MagicMock()
            picker.exec.return_value = True
            picker.selectedFiles.return_value = ["/tmp/deck.csv"]
            picker_cls = mocker.patch("ankihub.gui.webview.QFileDialog", return_value=picker)

            result = page.chooseFiles(QWebEnginePage.FileSelectionMode.FileSelectOpen, [], ["text/csv"])

            assert result == ["/tmp/deck.csv"]
            # Parent + WindowModal is what makes it a sheet, so focus returns to the dialog.
            picker_cls.assert_called_once_with(dialog)
            picker.setWindowModality.assert_called_once_with(Qt.WindowModality.WindowModal)
            picker.setMimeTypeFilters.assert_called_once_with(["text/csv", "application/octet-stream"])

    def test_choose_files_returns_empty_list_on_cancel(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        with anki_session_with_addon_data.profile_loaded():
            dialog = self._open_dialog(mocker, next_deterministic_uuid)
            page = dialog.web.page()

            picker = mocker.MagicMock()
            picker.exec.return_value = False
            mocker.patch("ankihub.gui.webview.QFileDialog", return_value=picker)

            result = page.chooseFiles(QWebEnginePage.FileSelectionMode.FileSelectOpen, [], [])

            assert result == []

    def test_dialog_stays_open_when_file_picker_is_cancelled(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        next_deterministic_uuid: Callable[[], uuid.UUID],
    ):
        # Cancelling the file picker must not dismiss the Smart Search dialog - it should
        # remain open (and, on macOS, in front rather than buried behind the main window).
        with anki_session_with_addon_data.profile_loaded():
            dialog = self._open_dialog(mocker, next_deterministic_uuid)
            assert dialog.isVisible()

            picker = mocker.MagicMock()
            picker.exec.return_value = False  # user cancelled
            mocker.patch("ankihub.gui.webview.QFileDialog", return_value=picker)

            dialog.web.page().chooseFiles(QWebEnginePage.FileSelectionMode.FileSelectOpen, [], [])

            assert not sip.isdeleted(dialog)
            assert dialog.isVisible()


@pytest.mark.qt_no_exception_capture
@pytest.mark.parametrize(
    "use_decorator, expected_present",
    [
        (True, True),
        (False, False),
    ],
)
def test_robust_filter(
    anki_session_with_addon_data: AnkiSession,
    qtbot: QtBot,
    use_decorator: bool,
    expected_present: bool,
):
    if use_decorator:

        @robust_filter
        def raise_exception(*args, **kwargs):
            raise Exception("Test exception")

    else:

        def raise_exception(*args, **kwargs):
            raise Exception("Test exception")

    raise_exception_spy = Mock(side_effect=raise_exception)

    overview_will_render_bottom.append(raise_exception_spy)

    with anki_session_with_addon_data.profile_loaded():
        # Trigger the hook by opening the overview
        aqt.mw.deckBrowser.set_current_deck(DeckId(1))
        qtbot.wait_until(lambda: raise_exception_spy.called)

        # The hook should only be present if the robust_filter decorator was used
        assert (raise_exception_spy in overview_will_render_bottom._hooks) is expected_present


@skip_test_fsrs_unsupported
@pytest.mark.parametrize(
    "with_review_history, expected_changed",
    [
        (True, True),
        (False, False),
    ],
)
def test_optimize_fsrs_parameters(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    import_ah_note: ImportAHNote,
    qtbot: QtBot,
    next_deterministic_id: Callable[[], int],
    with_review_history: bool,
    expected_changed: bool,
):
    with anki_session_with_addon_data.profile_loaded():
        anki_did = DeckId(next_deterministic_id())
        ah_did = install_ah_deck(anki_did=anki_did)

        aqt.mw.col.set_config("fsrs", True)

        # Create and import note
        note_info = import_ah_note(ah_did=ah_did, anki_did=anki_did)

        if with_review_history:
            # Generate synthetic histories and record them
            review_history = make_review_histories(num_cards=1, max_days=400)[0]
            record_review_histories(NoteId(note_info.anki_nid), review_history, max_days=400)

        # Set bad FSRS parameters
        deck_config = aqt.mw.col.decks.config_dict_for_deck_id(anki_did)
        fsrs_params_key = f"fsrsParams{FSRS_VERSION}"
        bad_fsrs_params = [0.1] * 17
        deck_config[fsrs_params_key] = bad_fsrs_params
        aqt.mw.col.decks.update_config(deck_config)

        # Run optimization
        with qtbot.wait_callback() as cb:
            _optimize_fsrs_parameters(deck_config["id"], on_done=cb)

        # Check if FSRS parameters were changed
        new_conf = aqt.mw.col.decks.config_dict_for_deck_id(anki_did)
        new_params = new_conf[fsrs_params_key]
        if expected_changed:
            assert new_params != bad_fsrs_params
            assert new_params
        else:
            assert new_params == bad_fsrs_params


FSRS_INTERVAL_DAYS = FSRS_OPTIMIZATION_REMINDER_INTERVAL_DAYS


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
@pytest.mark.parametrize(
    (
        "feature_flag_active, "
        "deck_installed, "
        "days_since_last_fsrs_optimize, "
        "days_since_last_reminder, "
        "expected_dialog_shown, "
        "expected_optimization_called"
    ),
    [
        # All conditions met, dialog should be shown and optimization called
        (True, True, FSRS_INTERVAL_DAYS, FSRS_INTERVAL_DAYS, True, True),
        (True, True, FSRS_INTERVAL_DAYS, None, True, True),
        # When any of the conditions is not met, dialog should not be shown, and optimization not called
        (False, True, FSRS_INTERVAL_DAYS, FSRS_INTERVAL_DAYS, False, False),
        (True, False, FSRS_INTERVAL_DAYS, FSRS_INTERVAL_DAYS, False, False),
        (True, True, 0, FSRS_INTERVAL_DAYS, False, False),
        (True, True, FSRS_INTERVAL_DAYS, 0, False, False),
    ],
)
def test_maybe_show_fsrs_optimization_reminder(
    anki_session_with_addon_data: AnkiSession,
    qtbot: QtBot,
    install_ah_deck: InstallAHDeck,
    set_feature_flag_state: SetFeatureFlagState,
    mocker: MockerFixture,
    latest_instance_tracker: LatestInstanceTracker,
    feature_flag_active: bool,
    deck_installed: bool,
    days_since_last_fsrs_optimize: int,
    days_since_last_reminder: int,
    expected_dialog_shown: bool,
    expected_optimization_called: bool,
):
    set_feature_flag_state("fsrs_reminder", is_active=feature_flag_active)

    with anki_session_with_addon_data.profile_loaded():
        if deck_installed:
            # Install the deck
            install_ah_deck(ah_did=config.anking_deck_id)

        # Mock days_since_last_fsrs_optimize and fsrs
        aqt.mw.col.set_config("fsrs", True)
        deck_configs_for_update = Mock(
            days_since_last_fsrs_optimize=days_since_last_fsrs_optimize,
            fsrs=True,
        )
        mocker.patch.object(
            aqt.mw.col.decks,
            "get_deck_configs_for_update",
            return_value=deck_configs_for_update,
        )

        config.set_last_fsrs_optimization_reminder_date(
            (date.today() - timedelta(days=days_since_last_reminder)) if days_since_last_reminder is not None else None
        )

        # Mock the optimize_fsrs_parameters function
        optimize_fsrs_parameters_mock = mocker.patch("ankihub.gui.optimize_fsrs_dialog._optimize_fsrs_parameters")

        # Track the reminder dialog
        latest_instance_tracker.track(_Dialog)

        # Call function
        maybe_show_fsrs_optimization_reminder()

        # Asssert whether the dialog was shown
        dialog = latest_instance_tracker.get_latest_instance(_Dialog)
        if expected_dialog_shown:
            assert dialog is not None, "expected a reminder dialog to appear"

            # Click the "Optimize" button
            optimize_button = next(b for b in dialog.button_box.buttons() if b.text() == "Optimize")
            optimize_button.click()
        else:
            assert dialog is None, "did not expect a dialog"

        # Assert the days since last FSRS optimization reminder is updated correctly if the dialog was shown
        assert config.get_days_since_last_fsrs_optimize_reminder() == (
            0 if expected_dialog_shown else days_since_last_reminder
        )

        # Assert whether the optimization was called
        if expected_optimization_called:
            qtbot.wait_until(lambda: optimize_fsrs_parameters_mock.called)
        else:
            qtbot.wait(300)
            optimize_fsrs_parameters_mock.assert_not_called()


@skip_test_fsrs_unsupported
def test_deck_configs_for_update_exposes_fsrs_fields(anki_session_with_addon_data):
    """Integration canary: ensure Anki's deck‐config still has the FSRS-related fields we expect."""
    with anki_session_with_addon_data.profile_loaded():
        deck_config = aqt.mw.col.decks.get_deck_configs_for_update(DeckId(1))

        assert hasattr(deck_config, "days_since_last_fsrs_optimize"), (
            "API change: days_since_last_fsrs_optimize no longer on DeckConfigForUpdate"
        )
        assert hasattr(deck_config, "fsrs"), "API change: fsrs flag no longer on DeckConfigForUpdate"

        assert isinstance(deck_config.days_since_last_fsrs_optimize, int)
        assert isinstance(deck_config.fsrs, bool)


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
def test_show_fsrs_optimization_reminder_skip_and_dont_show_again(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    mocker: MockerFixture,
    latest_instance_tracker: LatestInstanceTracker,
):
    # Start with the config flag enabled
    config.public_config["remind_to_optimize_fsrs_parameters"] = True
    save_public_config_mock = mocker.patch("ankihub.gui.deck_options.config.save_public_config")

    with anki_session_with_addon_data.profile_loaded():
        install_ah_deck(ah_did=config.anking_deck_id)

        latest_instance_tracker.track(_Dialog)
        _show_fsrs_optimization_reminder()

        dialog = latest_instance_tracker.get_latest_instance(_Dialog)
        assert dialog is not None, "expected the reminder dialog to appear"

        # Check "Don't show this again" and click Skip
        dialog.checkbox.setChecked(True)
        skip_button = next(b for b in dialog.button_box.buttons() if b.text() == "Skip")
        skip_button.click()

    # The config flag should now be False and saved
    assert config.public_config["remind_to_optimize_fsrs_parameters"] is False
    save_public_config_mock.assert_called_once()


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
class TestFSRSDeckOptions:
    """
    Test FSRS parameter backup and revert functionality in deck options.

    These tests require FSRS to be available (minimum Anki version with FSRS support)
    and use the current FSRS_VERSION from settings.

    Note: The backup system works as follows:
    - First backup call: Creates "current" entry
    - Second backup call: Moves "current" to "previous", creates new "current"
    - get_fsrs_parameters_from_backup() returns the "previous" entry
    - When there is no previous entry, reverting will clear the parameters
    """

    @pytest.mark.parametrize(
        "feature_flag_active,fsrs_enabled,use_anking_deck",
        [
            # If all conditions are met, the revert button should be visible
            (True, True, True),
            # If any condition is False, the revert button should not be visible
            (True, True, False),
            (False, True, True),
            (True, False, True),
        ],
    )
    @pytest.mark.sequential
    def test_revert_button_visibility(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        next_deterministic_uuid: Callable[[], uuid.UUID],
        set_feature_flag_state: SetFeatureFlagState,
        feature_flag_active: bool,
        fsrs_enabled: bool,
        use_anking_deck: bool,
    ):
        """Test that the revert button is only present when the feature flag and FSRS are enabled,
        and the deck is an AnkiHub deck."""
        entry_point.run()

        set_feature_flag_state("fsrs_revert_button", is_active=feature_flag_active)

        with anki_session_with_addon_data.profile_loaded():
            aqt.mw.col.set_config("fsrs", fsrs_enabled)

            ah_did = config.anking_deck_id if use_anking_deck else next_deterministic_uuid()
            install_ah_deck(ah_did=ah_did)
            deck_config = config.deck_config(ah_did)
            anki_did = DeckId(deck_config.anki_id)

            # Open deck options dialog
            dialog = self._open_deck_options_dialog(anki_did, qtbot=qtbot)

            # Button should exist only when all conditions are met
            button_should_exist = feature_flag_active and fsrs_enabled and use_anking_deck

            assert self._revert_button_exists(dialog, qtbot=qtbot, timeout=1000) == button_should_exist

    @pytest.mark.sequential
    def test_fsrs_parameters_backup_on_dialog_close(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
    ):
        """Test that FSRS parameters are automatically backed up when deck options dialog is closed."""
        set_feature_flag_state("fsrs_revert_button", is_active=True)
        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            aqt.mw.col.set_config("fsrs", True)

            ah_did = config.anking_deck_id
            install_ah_deck(ah_did=ah_did)

            deck_config = config.deck_config(ah_did)
            anki_did = DeckId(deck_config.anki_id)
            conf_id = aqt.mw.col.decks.config_dict_for_deck_id(anki_did)["id"]

            # Set initial FSRS parameters
            initial_params = [0.1] * 19
            self._set_fsrs_parameters(conf_id, initial_params)

            # Verify no backup exists initially
            backup_dict = config._get_fsrs_parameteters_backup_dict()
            assert str(conf_id) not in backup_dict

            # Open and close the deck options dialog
            dialog = self._open_deck_options_dialog(anki_did, qtbot=qtbot)
            self._close_deck_options_dialog(dialog)

            qtbot.wait(500)

            # Verify backup was created
            backup_dict = config._get_fsrs_parameteters_backup_dict()
            assert str(conf_id) in backup_dict

            # Check the backup
            current_entry = backup_dict[str(conf_id)].get("current", {})
            assert current_entry.get("version") == FSRS_VERSION
            assert current_entry.get("parameters") == initial_params

            previous_entry = backup_dict[str(conf_id)].get("previous", {})
            assert previous_entry.get("version") is None
            assert previous_entry.get("parameters") is None

            # Update FSRS parameters again to create a new backup
            new_params = [0.2] * 19
            self._set_fsrs_parameters(conf_id, new_params)

            # Open and close the deck options dialog
            dialog = self._open_deck_options_dialog(anki_did, qtbot=qtbot)
            self._close_deck_options_dialog(dialog)
            qtbot.wait(500)

            # Check that the backup was updated correctly
            backup_dict = config._get_fsrs_parameteters_backup_dict()
            current_entry = backup_dict[str(conf_id)].get("current", {})
            assert current_entry.get("version") == FSRS_VERSION
            assert current_entry.get("parameters") == new_params

            previous_entry = backup_dict[str(conf_id)].get("previous", {})
            assert previous_entry.get("version") == FSRS_VERSION
            assert previous_entry.get("parameters") == initial_params

    @pytest.mark.sequential
    def test_fsrs_parameters_revert_functionality(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        qtbot: QtBot,
        set_feature_flag_state: SetFeatureFlagState,
    ):
        """Test that the revert button restores previous FSRS parameters from backup."""
        set_feature_flag_state("fsrs_revert_button", is_active=True)
        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            aqt.mw.col.set_config("fsrs", True)

            ah_did = config.anking_deck_id
            install_ah_deck(ah_did=ah_did)

            deck_config = config.deck_config(ah_did)
            anki_did = DeckId(deck_config.anki_id)
            conf_id = aqt.mw.col.decks.config_dict_for_deck_id(anki_did)["id"]

            # Set initial parameters and create backup history
            original_params = [0.1] * 19
            self._set_fsrs_parameters(conf_id, original_params)
            assert _backup_fsrs_parameters(conf_id)

            # Set different parameters to create "previous" backup
            new_params = [0.2] * 19
            self._set_fsrs_parameters(conf_id, new_params)
            assert _backup_fsrs_parameters(conf_id)

            # Open deck options dialog
            dialog = self._open_deck_options_dialog(anki_did, qtbot=qtbot)

            # Wait for the revert button to be created
            assert self._revert_button_exists(dialog, qtbot=qtbot, timeout=500)
            assert self._is_revert_button_enabled(dialog, qtbot=qtbot)

            # Click revert button
            self._click_revert_button(dialog)
            qtbot.wait(500)

            assert not self._is_revert_button_enabled(dialog, qtbot=qtbot)

            self._close_deck_options_dialog(dialog)
            qtbot.wait(500)

            # Verify parameters were reverted to original
            assert get_fsrs_parameters(conf_id)[1] == original_params

    @pytest.mark.sequential
    def test_can_revert_from_fsrs_parameters_function(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        set_feature_flag_state: SetFeatureFlagState,
    ):
        """Test the _can_revert_from_fsrs_parameters utility function."""
        set_feature_flag_state("fsrs_revert_button", is_active=True)
        entry_point.run()

        with anki_session_with_addon_data.profile_loaded():
            ah_did = config.anking_deck_id
            install_ah_deck(ah_did=ah_did)

            deck_config = config.deck_config(ah_did)
            anki_did = DeckId(deck_config.anki_id)
            conf_id = aqt.mw.col.decks.config_dict_for_deck_id(anki_did)["id"]

            # Set up backup history
            original_params = [0.1] * 19
            self._set_fsrs_parameters(conf_id, original_params)
            assert _backup_fsrs_parameters(conf_id)

            new_params = [0.2] * 19
            self._set_fsrs_parameters(conf_id, new_params)
            assert _backup_fsrs_parameters(conf_id)

            # Verify backup exists
            backup_version, backup_params = config.get_fsrs_parameters_from_backup(conf_id)
            assert backup_version == FSRS_VERSION
            assert backup_params == original_params

            # Same parameters as backup - should not be able to revert
            assert not _can_revert_from_fsrs_parameters(conf_id, original_params)

            # Different parameters from backup - should be able to revert
            assert _can_revert_from_fsrs_parameters(conf_id, new_params)

    def _open_deck_options_dialog(self, anki_did: DeckId, qtbot: QtBot) -> DeckOptionsDialog:
        """Open the deck options dialog for the given deck."""
        deck = aqt.mw.col.decks.get(anki_did)

        with qtbot.wait_callback() as callback:
            deck_options_did_load.append(callback)
            dialog = DeckOptionsDialog(aqt.mw, deck)
            # Ignore save prompt as it can cause crashes/hangs
            dialog._close_event_has_cleaned_up = True

        deck_options_did_load.remove(callback)

        return dialog

    def _set_fsrs_parameters(self, conf_id: DeckConfigId, params: List[float]) -> None:
        """Set FSRS parameters for the given deck config."""
        deck_config = aqt.mw.col.decks.get_config(conf_id)
        deck_config[f"fsrsParams{FSRS_VERSION}"] = params
        aqt.mw.col.decks.update_config(deck_config)

    def _close_deck_options_dialog(self, dialog: DeckOptionsDialog) -> None:
        dialog.web.eval(
            """
            const saveBtn = document.querySelector("button .save")?.closest("button");
            if (!saveBtn) throw new Error("Save button not found");

            // Defer by one microtask so Svelte applies any pending changes first
            Promise.resolve().then(() => saveBtn.click());
            """
        )

    def _revert_button_exists(self, dialog: DeckOptionsDialog, qtbot: QtBot, timeout: int = 500) -> bool:
        """Check if the revert button element exists in the DOM."""
        with qtbot.wait_callback(timeout=timeout) as callback:
            dialog.web.evalWithCallback(
                "document.getElementById('revert-fsrs-parameters-btn') !== null",
                callback,
            )

        return callback.args[0] if callback.args else False

    def _is_revert_button_enabled(self, dialog: DeckOptionsDialog, qtbot) -> bool:
        """Check if the revert button is enabled."""
        if not self._revert_button_exists(dialog, qtbot=qtbot):
            return False

        with qtbot.wait_callback(timeout=500) as callback:
            dialog.web.evalWithCallback(
                "!document.getElementById('revert-fsrs-parameters-btn').disabled",
                callback,
            )

        return callback.args[0] if callback.args else False

    def _click_revert_button(self, dialog: DeckOptionsDialog) -> None:
        """Click the revert button in the dialog."""
        dialog.web.eval("document.getElementById('revert-fsrs-parameters-btn').click()")


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
def test_maybe_show_enable_fsrs_reminder(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    set_feature_flag_state: SetFeatureFlagState,
    latest_instance_tracker: LatestInstanceTracker,
):
    set_feature_flag_state("fsrs_reminder", is_active=True)

    with anki_session_with_addon_data.profile_loaded():
        install_ah_deck(ah_did=config.anking_deck_id)

        latest_instance_tracker.track(_Dialog)

        maybe_show_enable_fsrs_reminder()

        assert not aqt.mw.col.get_config("fsrs")

        dialog = latest_instance_tracker.get_latest_instance(_Dialog)
        assert dialog is not None, "expected a reminder dialog to appear"

        enable_button = next(b for b in dialog.button_box.buttons() if b.text() == "Enable FSRS")
        enable_button.click()
        assert aqt.mw.col.get_config("fsrs")


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
def test_maybe_show_enable_fsrs_reminder_fsrs_enabled(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    set_feature_flag_state: SetFeatureFlagState,
    latest_instance_tracker: LatestInstanceTracker,
):
    set_feature_flag_state("fsrs_reminder", is_active=True)

    with anki_session_with_addon_data.profile_loaded():
        aqt.mw.col.set_config("fsrs", True)
        install_ah_deck(ah_did=config.anking_deck_id)

        latest_instance_tracker.track(_Dialog)

        maybe_show_enable_fsrs_reminder()

        dialog = latest_instance_tracker.get_latest_instance(_Dialog)
        assert dialog is None
        assert aqt.mw.col.get_config("fsrs")


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
def test_maybe_show_enable_fsrs_reminder_no_anking_deck_installed(
    anki_session_with_addon_data: AnkiSession,
    set_feature_flag_state: SetFeatureFlagState,
    latest_instance_tracker: LatestInstanceTracker,
):
    set_feature_flag_state("fsrs_reminder", is_active=True)

    with anki_session_with_addon_data.profile_loaded():
        latest_instance_tracker.track(_Dialog)

        maybe_show_enable_fsrs_reminder()

        dialog = latest_instance_tracker.get_latest_instance(_Dialog)
        assert dialog is None, "expected a reminder dialog to appear"

        assert not aqt.mw.col.get_config("fsrs")


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
def test_maybe_show_enable_fsrs_reminder_no_feature_flag(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    set_feature_flag_state: SetFeatureFlagState,
    latest_instance_tracker: LatestInstanceTracker,
):
    set_feature_flag_state("fsrs_reminder", is_active=False)

    with anki_session_with_addon_data.profile_loaded():
        install_ah_deck(ah_did=config.anking_deck_id)

        latest_instance_tracker.track(_Dialog)

        maybe_show_enable_fsrs_reminder()

        dialog = latest_instance_tracker.get_latest_instance(_Dialog)
        assert dialog is None, "expected a reminder dialog to appear"

        assert not aqt.mw.col.get_config("fsrs")


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
def test_maybe_show_enable_fsrs_reminder_anki_version_too_low(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    set_feature_flag_state: SetFeatureFlagState,
    mocker: MockerFixture,
    latest_instance_tracker: LatestInstanceTracker,
):
    set_feature_flag_state("fsrs_reminder", is_active=True)

    mocker.patch(
        "ankihub.gui.enable_fsrs_dialog.ANKI_INT_VERSION",
        MIN_ANKI_VERSION_FOR_FSRS_FEATURES - 1,
    )

    with anki_session_with_addon_data.profile_loaded():
        install_ah_deck(ah_did=config.anking_deck_id)

        latest_instance_tracker.track(_Dialog)

        maybe_show_enable_fsrs_reminder()

        dialog = latest_instance_tracker.get_latest_instance(_Dialog)
        assert dialog is None, "expected no reminder dialog to appear due to low Anki version"
        assert not aqt.mw.col.get_config("fsrs")


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
def test_maybe_show_enable_fsrs_reminder_show_again_flag_false(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    set_feature_flag_state: SetFeatureFlagState,
    mocker: MockerFixture,
    latest_instance_tracker: LatestInstanceTracker,
):
    set_feature_flag_state("fsrs_reminder", is_active=True)

    with anki_session_with_addon_data.profile_loaded():
        install_ah_deck(ah_did=config.anking_deck_id)

        mocker.patch.object(config._private_config, "show_enable_fsrs_reminder", False)

        latest_instance_tracker.track(_Dialog)

        maybe_show_enable_fsrs_reminder()

        dialog = latest_instance_tracker.get_latest_instance(_Dialog)
        assert dialog is None, "expected no reminder dialog to appear due to show_enable_fsrs_reminder=False"
        assert not aqt.mw.col.get_config("fsrs")


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
def test_maybe_show_enable_fsrs_reminder_interval_reached(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    set_feature_flag_state: SetFeatureFlagState,
    latest_instance_tracker: LatestInstanceTracker,
):
    set_feature_flag_state("fsrs_reminder", is_active=True)

    with anki_session_with_addon_data.profile_loaded():
        install_ah_deck(ah_did=config.anking_deck_id)

        # Set last reminder as 30 days ago => interval reached
        config.set_last_enable_fsrs_reminder_date((date.today() - timedelta(days=ENABLE_FSRS_REMINDER_INTERVAL_DAYS)))

        latest_instance_tracker.track(_Dialog)

        maybe_show_enable_fsrs_reminder()

        dialog = latest_instance_tracker.get_latest_instance(_Dialog)
        assert dialog is not None, "expected a reminder dialog to appear after interval reached"

        enable_button = next(b for b in dialog.button_box.buttons() if b.text() == "Enable FSRS")
        enable_button.click()
        assert aqt.mw.col.get_config("fsrs")


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
def test_maybe_show_enable_fsrs_reminder_interval_not_reached(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    set_feature_flag_state: SetFeatureFlagState,
    latest_instance_tracker: LatestInstanceTracker,
):
    set_feature_flag_state("fsrs_reminder", is_active=True)

    with anki_session_with_addon_data.profile_loaded():
        install_ah_deck(ah_did=config.anking_deck_id)

        # Set last reminder as today => interval not reached
        config.set_last_enable_fsrs_reminder_date(date.today())

        latest_instance_tracker.track(_Dialog)

        maybe_show_enable_fsrs_reminder()

        dialog = latest_instance_tracker.get_latest_instance(_Dialog)
        assert dialog is None, "expected no reminder dialog to appear due to recent reminder"
        assert not aqt.mw.col.get_config("fsrs")


@skip_test_fsrs_unsupported
@pytest.mark.qt_no_exception_capture
def test_show_enable_fsrs_reminder_skip_and_dont_show_again(
    anki_session_with_addon_data: AnkiSession,
    install_ah_deck: InstallAHDeck,
    latest_instance_tracker: LatestInstanceTracker,
    set_feature_flag_state: SetFeatureFlagState,
):
    set_feature_flag_state("fsrs_reminder", is_active=True)

    with anki_session_with_addon_data.profile_loaded():
        install_ah_deck(ah_did=config.anking_deck_id)

        latest_instance_tracker.track(_Dialog)

        maybe_show_enable_fsrs_reminder()

        dialog = latest_instance_tracker.get_latest_instance(_Dialog)
        assert dialog is not None, "expected a reminder dialog to appear"

        # Check "Don't show this again" and click Skip
        dialog.checkbox.setChecked(True)
        skip_button = next(b for b in dialog.button_box.buttons() if b.text() == "Skip")
        skip_button.click()

        assert not aqt.mw.col.get_config("fsrs")
        assert not config._private_config.show_enable_fsrs_reminder


class TestBlockExamSubdecks:
    def test_create_block_exam_subdeck(
        self,
        anki_session_with_addon_data: AnkiSession,
    ):
        """Test creating a block exam subdeck for a regular (non-AnkiHub) deck."""
        with anki_session_with_addon_data.profile_loaded():
            # Create a regular non-AnkiHub deck
            root_deck_id = create_anki_deck("Regular Deck")
            root_deck = aqt.mw.col.decks.get(root_deck_id)

            # Set a custom deck options group for the main deck
            custom_options = aqt.mw.col.decks.add_config("Test Options Group")
            root_deck["conf"] = custom_options["id"]
            aqt.mw.col.decks.update(root_deck)

            # Test creating a new subdeck
            due_date = (date.today() + timedelta(days=7)).strftime("%Y-%m-%d")
            subdeck_name, was_renamed = create_block_exam_subdeck(
                root_deck_id, "Test Subdeck", due_date, origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
            )

            assert subdeck_name == "Test Subdeck"
            assert not was_renamed

            # Verify subdeck was created
            root_deck_name = aqt.mw.col.decks.name_if_exists(root_deck_id)
            full_name = f"{root_deck_name}::Test Subdeck"
            subdeck = aqt.mw.col.decks.by_name(full_name)
            assert subdeck is not None

            # Verify subdeck inherits parent deck's option group
            assert subdeck["conf"] == custom_options["id"]
            assert subdeck["conf"] == root_deck["conf"]

            # Verify configuration was saved
            subdeck_config = config.get_block_exam_subdeck_config(subdeck["id"])
            saved_due_date = subdeck_config.due_date if subdeck_config else None
            assert saved_due_date == due_date

    def test_create_subdeck_with_conflict(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id

            # Create first subdeck
            subdeck_name1, was_renamed1 = create_block_exam_subdeck(
                root_deck_id,
                "Test Subdeck",
                due_date=None,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )
            assert subdeck_name1 == "Test Subdeck"
            assert not was_renamed1

            # Create second subdeck with same name
            subdeck_name2, was_renamed2 = create_block_exam_subdeck(
                root_deck_id,
                "Test Subdeck",
                due_date=None,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )
            assert subdeck_name2 == "Test Subdeck (1)"
            assert was_renamed2

    def test_create_subdeck_without_due_date(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id

            # Create subdeck without due date
            subdeck_name, was_renamed = create_block_exam_subdeck(
                root_deck_id,
                "No Date Subdeck",
                due_date=None,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )
            assert subdeck_name == "No Date Subdeck"
            assert not was_renamed

            # Verify subdeck was created but no configuration was saved
            root_deck_name = aqt.mw.col.decks.name_if_exists(root_deck_id)
            full_name = f"{root_deck_name}::No Date Subdeck"
            subdeck = aqt.mw.col.decks.by_name(full_name)
            assert subdeck is not None

            subdeck_config = config.get_block_exam_subdeck_config(subdeck["id"])
            saved_due_date = subdeck_config.due_date if subdeck_config else None
            assert saved_due_date is None

    def test_create_subdeck_deck_not_found(
        self,
        anki_session_with_addon_data: AnkiSession,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Try to create subdeck for non-existent deck
            fake_deck_id = DeckId(999999)
            with pytest.raises(ValueError, match="Root deck not found"):
                create_block_exam_subdeck(
                    fake_deck_id,
                    "Test Subdeck",
                    due_date=None,
                    origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
                )

    def test_add_notes_to_block_exam_subdeck(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        add_anki_note: AddAnkiNote,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id

            # Create a subdeck first
            due_date = (date.today() + timedelta(days=5)).strftime("%Y-%m-%d")
            subdeck_name, _ = create_block_exam_subdeck(
                root_deck_id, "Notes Subdeck", due_date, origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
            )

            # Create some notes
            note1 = add_anki_note(anki_did=root_deck_id)
            note2 = add_anki_note(anki_did=root_deck_id)
            note_ids = [note1.id, note2.id]

            # Add notes to subdeck with new due date
            new_due_date = (date.today() + timedelta(days=10)).strftime("%Y-%m-%d")
            added_count = add_notes_to_block_exam_subdeck(
                root_deck_id,
                subdeck_name,
                note_ids,
                new_due_date,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )

            # Verify return value shows 2 notes were moved
            assert added_count == 2

            # Verify notes are actually in the subdeck
            root_deck_name = aqt.mw.col.decks.name_if_exists(root_deck_id)
            full_subdeck_name = f"{root_deck_name}::{subdeck_name}"
            subdeck = aqt.mw.col.decks.by_name(full_subdeck_name)
            notes_in_subdeck = aqt.mw.col.find_notes(f'"deck:{full_subdeck_name}"')
            assert len(notes_in_subdeck) == 2
            assert note1.id in notes_in_subdeck
            assert note2.id in notes_in_subdeck

            # Verify configuration was updated with new due date
            subdeck_config = config.get_block_exam_subdeck_config(subdeck["id"])
            saved_due_date = subdeck_config.due_date if subdeck_config else None
            assert saved_due_date == new_due_date

    def test_add_notes_to_block_exam_subdeck_with_some_already_in_subdeck(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        add_anki_note: AddAnkiNote,
    ):
        """Test that only notes not already in subdeck are moved."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id

            # Create a subdeck
            due_date = (date.today() + timedelta(days=5)).strftime("%Y-%m-%d")
            subdeck_name, _ = create_block_exam_subdeck(
                root_deck_id,
                "Mixed Subdeck",
                due_date,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )

            # Create 3 notes in parent deck
            note1 = add_anki_note(anki_did=root_deck_id)
            note2 = add_anki_note(anki_did=root_deck_id)
            note3 = add_anki_note(anki_did=root_deck_id)

            # Move 2 notes to subdeck first
            first_added = add_notes_to_block_exam_subdeck(
                root_deck_id,
                subdeck_name,
                [note1.id, note2.id],
                due_date,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )
            assert first_added == 2

            # Now try to add all 3 notes - only note3 should be moved
            all_note_ids = [note1.id, note2.id, note3.id]
            added_count = add_notes_to_block_exam_subdeck(
                root_deck_id,
                subdeck_name,
                all_note_ids,
                due_date,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )

            # Verify return value shows only 1 note was moved (note3)
            assert added_count == 1

            # Verify all 3 notes are in the subdeck
            root_deck_name = aqt.mw.col.decks.name_if_exists(root_deck_id)
            full_subdeck_name = f"{root_deck_name}::{subdeck_name}"
            notes_in_subdeck = aqt.mw.col.find_notes(f'"deck:{full_subdeck_name}"')
            assert len(notes_in_subdeck) == 3
            assert note1.id in notes_in_subdeck
            assert note2.id in notes_in_subdeck
            assert note3.id in notes_in_subdeck

    @pytest.mark.qt_no_exception_capture
    def test_add_notes_to_block_exam_subdeck_unsuspends_notes(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        add_anki_note: AddAnkiNote,
        qtbot: QtBot,
    ):
        """Test that notes are unsuspended when unsuspend_notes=True."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id

            # Create a subdeck
            due_date = (date.today() + timedelta(days=5)).strftime("%Y-%m-%d")
            subdeck_name, _ = create_block_exam_subdeck(
                root_deck_id,
                "Unsuspend Test Subdeck",
                due_date,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )

            # Create notes and suspend their cards
            note1 = add_anki_note(anki_did=root_deck_id)
            note2 = add_anki_note(anki_did=root_deck_id)

            # Suspend all cards
            card1 = note1.cards()[0]
            card2 = note2.cards()[0]
            aqt.mw.col.sched.suspend_cards([card1.id, card2.id])

            # Verify cards are suspended
            assert aqt.mw.col.get_card(card1.id).queue == QUEUE_TYPE_SUSPENDED
            assert aqt.mw.col.get_card(card2.id).queue == QUEUE_TYPE_SUSPENDED

            # Add notes to subdeck with unsuspend_notes=True
            added_count = add_notes_to_block_exam_subdeck(
                root_deck_id,
                subdeck_name,
                [note1.id, note2.id],
                due_date,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
                unsuspend_notes=True,
            )

            assert added_count == 2

            # Wait for background unsuspend to complete
            qtbot.wait_until(lambda: aqt.mw.col.get_card(card1.id).queue != QUEUE_TYPE_SUSPENDED)

            # Verify cards are now unsuspended
            assert aqt.mw.col.get_card(card1.id).queue != QUEUE_TYPE_SUSPENDED
            assert aqt.mw.col.get_card(card2.id).queue != QUEUE_TYPE_SUSPENDED

    def test_add_notes_to_block_exam_subdeck_does_not_unsuspend_by_default(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        add_anki_note: AddAnkiNote,
        qtbot: QtBot,
    ):
        """Test that notes remain suspended when unsuspend_notes=False (default)."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id

            # Create a subdeck
            due_date = (date.today() + timedelta(days=5)).strftime("%Y-%m-%d")
            subdeck_name, _ = create_block_exam_subdeck(
                root_deck_id,
                "No Unsuspend Subdeck",
                due_date,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )

            # Create notes and suspend their cards
            note1 = add_anki_note(anki_did=root_deck_id)
            note2 = add_anki_note(anki_did=root_deck_id)

            # Suspend all cards
            card1 = note1.cards()[0]
            card2 = note2.cards()[0]
            aqt.mw.col.sched.suspend_cards([card1.id, card2.id])

            # Verify cards are suspended
            assert aqt.mw.col.get_card(card1.id).queue == QUEUE_TYPE_SUSPENDED
            assert aqt.mw.col.get_card(card2.id).queue == QUEUE_TYPE_SUSPENDED

            # Add notes to subdeck without unsuspend parameter (defaults to False)
            added_count = add_notes_to_block_exam_subdeck(
                root_deck_id,
                subdeck_name,
                [note1.id, note2.id],
                due_date,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )

            assert added_count == 2

            # Wait to ensure no background unsuspend happens
            qtbot.wait(100)

            # Verify cards remain suspended
            assert aqt.mw.col.get_card(card1.id).queue == QUEUE_TYPE_SUSPENDED
            assert aqt.mw.col.get_card(card2.id).queue == QUEUE_TYPE_SUSPENDED

    @pytest.mark.qt_no_exception_capture
    def test_add_notes_to_block_exam_subdeck_unsuspends_all_notes_including_already_in_subdeck(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        add_anki_note: AddAnkiNote,
        qtbot: QtBot,
    ):
        """Test that unsuspend applies to all notes, including those already in subdeck."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id

            # Create a subdeck
            due_date = (date.today() + timedelta(days=5)).strftime("%Y-%m-%d")
            subdeck_name, _ = create_block_exam_subdeck(
                root_deck_id,
                "Partial Unsuspend Subdeck",
                due_date,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )

            # Create 3 notes
            note1 = add_anki_note(anki_did=root_deck_id)
            note2 = add_anki_note(anki_did=root_deck_id)
            note3 = add_anki_note(anki_did=root_deck_id)

            # Suspend all cards
            card1 = note1.cards()[0]
            card2 = note2.cards()[0]
            card3 = note3.cards()[0]
            aqt.mw.col.sched.suspend_cards([card1.id, card2.id, card3.id])

            # Add first 2 notes to subdeck without unsuspending
            first_added = add_notes_to_block_exam_subdeck(
                root_deck_id,
                subdeck_name,
                [note1.id, note2.id],
                due_date,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
            )
            assert first_added == 2

            # Verify cards 1 and 2 are still suspended
            assert aqt.mw.col.get_card(card1.id).queue == QUEUE_TYPE_SUSPENDED
            assert aqt.mw.col.get_card(card2.id).queue == QUEUE_TYPE_SUSPENDED

            # Now add all 3 notes with unsuspend_notes=True
            # Only note3 should be moved, but all 3 should be unsuspended
            added_count = add_notes_to_block_exam_subdeck(
                root_deck_id,
                subdeck_name,
                [note1.id, note2.id, note3.id],
                due_date,
                origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
                unsuspend_notes=True,
            )

            assert added_count == 1  # Only note3 was moved

            # Wait for background unsuspend to complete
            qtbot.wait_until(lambda: aqt.mw.col.get_card(card1.id).queue != QUEUE_TYPE_SUSPENDED)

            # Verify all 3 cards are now unsuspended
            assert aqt.mw.col.get_card(card1.id).queue != QUEUE_TYPE_SUSPENDED
            assert aqt.mw.col.get_card(card2.id).queue != QUEUE_TYPE_SUSPENDED
            assert aqt.mw.col.get_card(card3.id).queue != QUEUE_TYPE_SUSPENDED

    def test_add_notes_deck_not_found(
        self,
        anki_session_with_addon_data: AnkiSession,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Try to add notes for non-existent deck
            fake_deck_id = DeckId(999999)
            with pytest.raises(ValueError, match="Root deck not found"):
                add_notes_to_block_exam_subdeck(
                    fake_deck_id,
                    "Non-existent",
                    [NoteId(1), NoteId(2), NoteId(3)],
                    due_date=None,
                    origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
                )

    def test_add_notes_subdeck_not_found(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id

            # Try to add notes to non-existent subdeck
            with pytest.raises(ValueError, match="Subdeck .* not found"):
                add_notes_to_block_exam_subdeck(
                    root_deck_id,
                    "Non-existent Subdeck",
                    [NoteId(1), NoteId(2), NoteId(3)],
                    due_date=None,
                    origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH,
                )

    def test_config_methods(
        self,
        anki_session_with_addon_data: AnkiSession,
    ):
        with anki_session_with_addon_data.profile_loaded():
            # Test initially empty
            assert config.get_block_exam_subdecks() == []

            # Test adding configuration
            test_subdeck_id = DeckId(999)
            config.upsert_block_exam_subdeck(
                test_subdeck_id, due_date="2024-12-31", origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
            )

            # Test retrieving configuration
            configs = config.get_block_exam_subdecks()
            assert len(configs) == 1
            assert configs[0].subdeck_id == test_subdeck_id
            assert configs[0].due_date == "2024-12-31"
            assert configs[0].config_origin == BlockExamSubdeckOrigin.SMART_SEARCH

            # Test getting config by subdeck_id
            subdeck_config = config.get_block_exam_subdeck_config(test_subdeck_id)
            assert subdeck_config is not None
            assert subdeck_config.due_date == "2024-12-31"
            assert subdeck_config.config_origin == BlockExamSubdeckOrigin.SMART_SEARCH

            # Test getting config for non-existent
            subdeck_config = config.get_block_exam_subdeck_config(DeckId(888))
            assert subdeck_config is None

            # Test updating existing configuration (should preserve origin)
            config.upsert_block_exam_subdeck(
                test_subdeck_id, due_date="2025-01-15", origin_hint=BlockExamSubdeckOrigin.DECK_CONTEXT_MENU
            )

            # Should still only have one config but with updated date and preserved origin
            configs = config.get_block_exam_subdecks()
            assert len(configs) == 1
            assert configs[0].due_date == "2025-01-15"
            assert configs[0].config_origin == BlockExamSubdeckOrigin.SMART_SEARCH  # Origin preserved

            # Test removing configuration
            config.remove_block_exam_subdeck(test_subdeck_id)
            configs = config.get_block_exam_subdecks()
            assert len(configs) == 0

            # Test removing non-existent configuration (should not error)
            config.remove_block_exam_subdeck(DeckId(999))
            configs = config.get_block_exam_subdecks()
            assert len(configs) == 0

    def test_set_due_date_on_regular_subdeck(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
    ):
        """Test setting due date on a regular subdeck (not created through block exam dialog)."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id
            root_deck_name = aqt.mw.col.decks.name_if_exists(root_deck_id)

            # Create a regular subdeck manually (not through create_block_exam_subdeck)
            subdeck_name = f"{root_deck_name}::Regular Subdeck"
            subdeck_id = DeckId(aqt.mw.col.decks.add_normal_deck_with_name(subdeck_name).id)

            # Verify no config exists initially
            subdeck_config = config.get_block_exam_subdeck_config(subdeck_id)
            assert subdeck_config is None

            # Set due date on the regular subdeck
            due_date = (date.today() + timedelta(days=7)).strftime("%Y-%m-%d")
            set_subdeck_due_date(subdeck_id, due_date, origin_hint=BlockExamSubdeckOrigin.DECK_CONTEXT_MENU)

            # Verify config was created with the due date
            subdeck_config = config.get_block_exam_subdeck_config(subdeck_id)
            saved_due_date = subdeck_config.due_date if subdeck_config else None
            assert saved_due_date == due_date

    def test_move_subdeck_to_main_deck_with_nested_subdecks(
        self,
        anki_session_with_addon_data: AnkiSession,
        install_ah_deck: InstallAHDeck,
        add_anki_note: AddAnkiNote,
    ):
        """Test moving a subdeck with nested children moves all notes to main deck."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()
            deck_config = config.deck_config(ah_did)
            main_deck_id = deck_config.anki_id
            main_deck_name = aqt.mw.col.decks.name_if_exists(main_deck_id)

            # Create subdeck hierarchy: Main::Block Exam::Nested
            due_date = (date.today() + timedelta(days=7)).strftime("%Y-%m-%d")
            subdeck_name, _ = create_block_exam_subdeck(
                main_deck_id, "Block Exam", due_date, origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
            )

            subdeck_full_name = f"{main_deck_name}::{subdeck_name}"
            subdeck_id = aqt.mw.col.decks.id_for_name(subdeck_full_name)

            nested_subdeck_name = f"{subdeck_full_name}::Nested"
            nested_subdeck_id = create_anki_deck(nested_subdeck_name)

            # Create notes at each level
            note_main = add_anki_note(anki_did=main_deck_id)
            note_subdeck = add_anki_note(anki_did=subdeck_id)
            note_nested = add_anki_note(anki_did=nested_subdeck_id)

            # Verify initial card locations
            assert note_main.cards()[0].did == main_deck_id
            assert note_subdeck.cards()[0].did == subdeck_id
            assert note_nested.cards()[0].did == nested_subdeck_id

            # Move subdeck to main deck
            result = move_subdeck_to_main_deck(subdeck_id)

            # Verify return value - should be 2 notes (subdeck + nested)
            assert result == 2

            # Verify all notes from subdeck hierarchy moved to main deck
            note_main = aqt.mw.col.get_note(note_main.id)
            note_subdeck = aqt.mw.col.get_note(note_subdeck.id)
            note_nested = aqt.mw.col.get_note(note_nested.id)

            assert note_main.cards()[0].did == main_deck_id
            assert note_subdeck.cards()[0].did == main_deck_id
            assert note_nested.cards()[0].did == main_deck_id

            # Verify subdeck hierarchy was deleted
            assert aqt.mw.col.decks.id_for_name(subdeck_full_name) is None
            assert aqt.mw.col.decks.id_for_name(nested_subdeck_name) is None

            # Verify config was removed
            subdeck_config = config.get_block_exam_subdeck_config(subdeck_id)
            assert subdeck_config is None

    def test_move_subdeck_to_main_deck_without_config(
        self,
        anki_session_with_addon_data: AnkiSession,
        add_anki_note: AddAnkiNote,
    ):
        """Test removing a regular subdeck that doesn't have a BlockExamSubdeckConfig."""
        with anki_session_with_addon_data.profile_loaded():
            main_deck_id = create_anki_deck("Test Deck")
            main_deck_name = aqt.mw.col.decks.name_if_exists(main_deck_id)

            # Create a regular subdeck
            subdeck_name = f"{main_deck_name}::Regular Subdeck"
            subdeck_id = create_anki_deck(subdeck_name)

            # Add a note to the subdeck
            note = add_anki_note(anki_did=subdeck_id)

            # Verify no config exists for this subdeck
            subdeck_config = config.get_block_exam_subdeck_config(subdeck_id)
            assert subdeck_config is None

            # Move subdeck to main deck (should work without config)
            result = move_subdeck_to_main_deck(subdeck_id)

            # Verify return value - should be 1 note
            assert result == 1

            # Verify note was moved to main deck
            note = aqt.mw.col.get_note(note.id)
            assert note.cards()[0].did == main_deck_id

            # Verify subdeck was deleted
            assert aqt.mw.col.decks.id_for_name(subdeck_name) is None

    def test_move_subdeck_to_main_deck_with_root_deck(
        self,
        anki_session_with_addon_data: AnkiSession,
    ):
        """Test calling move_subdeck_to_main_deck on a root deck only removes config."""
        with anki_session_with_addon_data.profile_loaded():
            root_deck_id = create_anki_deck("Test Deck")

            with pytest.raises(ValueError, match="The provided deck isn't a subdeck."):
                # Call move_subdeck_to_main_deck on the root deck
                move_subdeck_to_main_deck(root_deck_id)


class TestBlockExamSubdeckDialog:
    def setup_method(self):
        """Set up test fixtures."""
        self.note_ids = [NoteId(1), NoteId(2), NoteId(3)]

    def test_dialog_creation_and_initial_screen(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
    ):
        """Test dialog creates successfully and shows initial screen."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            # Mock no existing subdecks
            mocker.patch("aqt.mw.col.decks.children", return_value=[])

            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id
            dialog = BlockExamSubdeckDialog(root_deck_id, self.note_ids, parent=None)
            qtbot.addWidget(dialog)

            # Check dialog was created and configured properly
            assert dialog.root_deck_id == root_deck_id
            assert dialog.note_ids == self.note_ids
            assert dialog.parent() is None

            # Should start with create screen since no subdecks exist
            assert hasattr(dialog, "name_input")
            assert hasattr(dialog, "date_input")
            assert hasattr(dialog, "create_button")

    def test_choose_subdeck_screen_with_existing_subdecks(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
    ):
        """Test choose subdeck screen displays correctly with existing subdecks."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            # Create some test subdecks
            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id
            root_deck_name = aqt.mw.col.decks.name_if_exists(root_deck_id)
            subdeck1_id = DeckId(aqt.mw.col.decks.add_normal_deck_with_name(f"{root_deck_name}::Test Subdeck 1").id)
            aqt.mw.col.decks.add_normal_deck_with_name(f"{root_deck_name}::Test Subdeck 2")
            aqt.mw.col.decks.add_normal_deck_with_name(f"{root_deck_name}::Test Subdeck 2::Nested")

            # Add block exam configuration for one of them
            config.upsert_block_exam_subdeck(
                subdeck1_id, due_date="2024-12-31", origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
            )

            dialog = BlockExamSubdeckDialog(root_deck_id, self.note_ids, parent=None)
            qtbot.addWidget(dialog)

            # Should show choose screen since subdecks exist
            assert hasattr(dialog, "subdeck_list")
            assert hasattr(dialog, "filter_input")

            # Should have subdecks in the list
            assert dialog.subdeck_list.count() == 3

    def test_subdeck_selection_shows_add_notes_screen(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
    ):
        """Test selecting a subdeck shows add notes screen."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            # Create a test subdeck
            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id
            root_deck_name = aqt.mw.col.decks.name_if_exists(root_deck_id)
            aqt.mw.col.decks.add_normal_deck_with_name(f"{root_deck_name}::Test Subdeck").id

            dialog = BlockExamSubdeckDialog(root_deck_id, self.note_ids, parent=None)
            qtbot.addWidget(dialog)

            # Should be on choose screen
            assert hasattr(dialog, "subdeck_list")

            # Select first item
            dialog.subdeck_list.setCurrentRow(0)

            # Simulate selecting subdeck
            dialog._on_subdeck_selected()
            qtbot.wait(100)

            # Should be on add notes screen
            assert hasattr(dialog, "add_notes_button")
            assert dialog.selected_subdeck_name == "Test Subdeck"

    def test_create_subdeck_screen_validation(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
    ):
        """Test create screen validates input and enables create button appropriately."""
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            # Mock no existing subdecks
            mocker.patch("aqt.mw.col.decks.children", return_value=[])

            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id
            dialog = BlockExamSubdeckDialog(root_deck_id, self.note_ids, parent=None)
            qtbot.addWidget(dialog)

            # Should be on create screen
            assert hasattr(dialog, "name_input")
            assert hasattr(dialog, "date_input")
            assert hasattr(dialog, "create_button")

            # Initially create button should be disabled (no name entered)
            assert dialog.create_button.isEnabled() is False

            # Enter a valid name
            dialog.name_input.setText("Valid Exam Name")
            qtbot.wait(100)

            # Should be enabled now (date is set to today by default)
            assert dialog.create_button.isEnabled() is True

            # Test invalid name disables button
            dialog.name_input.setText("Invalid:Name")  # Contains invalid character
            qtbot.wait(100)
            assert dialog.create_button.isEnabled() is True  # Button state is only based on non-empty text

    def test_dialog_finished_sets_add_succeeded(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            mocker.patch("aqt.mw.col.decks.children", return_value=[])

            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id
            dialog = BlockExamSubdeckDialog(root_deck_id, self.note_ids, parent=None)
            qtbot.addWidget(dialog)

            mocker.patch("ankihub.gui.block_exam_dialog.create_block_exam_subdeck", return_value=("Test Subdeck", None))
            mocker.patch("ankihub.gui.block_exam_dialog.add_notes_to_block_exam_subdeck", return_value=3)

            assert dialog.add_succeeded is False
            dialog.name_input.setText("Test Subdeck")
            dialog._on_create_subdeck()

            assert dialog.add_succeeded is True

    def test_reject_does_not_set_add_succeeded(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            mocker.patch("aqt.mw.col.decks.children", return_value=[])

            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id
            dialog = BlockExamSubdeckDialog(root_deck_id, self.note_ids, parent=None)
            qtbot.addWidget(dialog)

            assert dialog.add_succeeded is False
            dialog.reject()
            assert dialog.add_succeeded is False

    def test_dialog_zero_added_still_emits_added_status(
        self,
        anki_session_with_addon_data: AnkiSession,
        qtbot: QtBot,
        install_ah_deck: InstallAHDeck,
        mocker: MockerFixture,
    ):
        with anki_session_with_addon_data.profile_loaded():
            ah_did = install_ah_deck()

            mocker.patch("aqt.mw.col.decks.children", return_value=[])

            tooltip_mock = mocker.patch("ankihub.gui.block_exam_dialog.tooltip")

            deck_config = config.deck_config(ah_did)
            root_deck_id = deck_config.anki_id
            dialog = BlockExamSubdeckDialog(root_deck_id, self.note_ids, parent=None)
            qtbot.addWidget(dialog)

            mocker.patch("ankihub.gui.block_exam_dialog.create_block_exam_subdeck", return_value=("Test Subdeck", None))
            mocker.patch("ankihub.gui.block_exam_dialog.add_notes_to_block_exam_subdeck", return_value=0)

            dialog.name_input.setText("Test Subdeck")
            dialog._on_create_subdeck()

            assert dialog.add_succeeded is True
            tooltip_mock.assert_called_once_with("All selected notes are already in 'Test Subdeck'", parent=aqt.mw)


class TestGetExpiredBlockExamSubdecks:
    """Tests for get_expired_block_exam_subdecks function."""

    def test_get_expired_block_exam_subdecks_no_subdecks(
        self,
        anki_session_with_addon_data: AnkiSession,
    ):
        """Test function returns empty list when no subdecks exist."""
        with anki_session_with_addon_data.profile_loaded():
            # Ensure no existing configurations
            config._private_config.block_exams_subdecks = []

            expired = get_expired_block_exam_subdecks()
            assert expired == []

    def test_get_expired_block_exam_subdecks_none_expired(
        self,
        anki_session_with_addon_data: AnkiSession,
    ):
        """Test function returns empty list when no subdecks are expired."""
        with anki_session_with_addon_data.profile_loaded():
            # Create future due dates
            future_date1 = (date.today() + timedelta(days=1)).strftime("%Y-%m-%d")
            future_date2 = (date.today() + timedelta(days=7)).strftime("%Y-%m-%d")

            # Add configurations
            config.upsert_block_exam_subdeck(
                DeckId(100), due_date=future_date1, origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
            )
            config.upsert_block_exam_subdeck(
                DeckId(200), due_date=future_date2, origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
            )

            expired = get_expired_block_exam_subdecks()
            assert expired == []

    def test_get_expired_block_exam_subdecks_with_expired(
        self,
        anki_session_with_addon_data: AnkiSession,
    ):
        """Test function identifies expired subdecks correctly."""
        with anki_session_with_addon_data.profile_loaded():
            # Create past, today, and future due dates
            past_date = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
            today_date = date.today().strftime("%Y-%m-%d")
            future_date = (date.today() + timedelta(days=1)).strftime("%Y-%m-%d")

            # Add configurations
            config.upsert_block_exam_subdeck(
                DeckId(1), due_date=past_date, origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
            )
            config.upsert_block_exam_subdeck(
                DeckId(2), due_date=today_date, origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
            )
            config.upsert_block_exam_subdeck(
                DeckId(3), due_date=future_date, origin_hint=BlockExamSubdeckOrigin.SMART_SEARCH
            )

            expired = get_expired_block_exam_subdecks()

            # Should return the two expired subdecks
            assert len(expired) == 2
            expired_subdeck_ids = [config.subdeck_id for config in expired]
            assert DeckId(1) in expired_subdeck_ids  # past date
            assert DeckId(2) in expired_subdeck_ids  # today's date
            assert DeckId(3) not in expired_subdeck_ids  # future date


class TestNoteIdsInDeckHierarchy:
    """Tests for note_ids_in_deck_hierarchy utility function."""

    @staticmethod
    def _create_filtered_deck_for_search(mw: AnkiQt, name: str, search: str) -> DeckId:
        """Helper to create a filtered deck with a search term."""
        filtered_deck = mw.col.sched.get_or_create_filtered_deck(DeckId(0))
        filtered_deck.name = name
        filtered_deck.config.search_terms.pop(0)
        filtered_deck.config.search_terms.append(
            FilteredDeckConfig.SearchTerm(
                search=search,
                limit=100,
            )
        )
        mw.col.sched.add_or_update_filtered_deck(filtered_deck)
        return mw.col.decks.id_for_name(name)

    def test_basic_deck_with_subdecks(
        self,
        anki_session_with_addon_data: AnkiSession,
        add_anki_note: AddAnkiNote,
    ):
        """Test basic case: deck with subdecks returns all note IDs."""
        with anki_session_with_addon_data.profile_loaded():
            # Create deck hierarchy
            parent_deck_id = create_anki_deck("Parent")
            child_deck_id = create_anki_deck("Parent::Child")

            # Create notes in both decks
            note1 = add_anki_note(anki_did=parent_deck_id)
            note2 = add_anki_note(anki_did=child_deck_id)

            # Get all note IDs in hierarchy
            nids = note_ids_in_deck_hierarchy(parent_deck_id)

            assert set(nids) == {note1.id, note2.id}

    def test_include_self_false(
        self,
        anki_session_with_addon_data: AnkiSession,
        add_anki_note: AddAnkiNote,
    ):
        """Test include_self=False returns only subdeck notes."""
        with anki_session_with_addon_data.profile_loaded():
            # Create deck hierarchy
            parent_deck_id = create_anki_deck("Parent")
            child_deck_id = create_anki_deck("Parent::Child")

            # Create notes in both decks
            _ = add_anki_note(anki_did=parent_deck_id)
            note2 = add_anki_note(anki_did=child_deck_id)

            # Get only subdeck note IDs
            nids = note_ids_in_deck_hierarchy(parent_deck_id, include_self=False)

            assert set(nids) == {note2.id}

    def test_nested_subdecks(
        self,
        anki_session_with_addon_data: AnkiSession,
        add_anki_note: AddAnkiNote,
    ):
        """Test deeply nested subdecks (3+ levels) are all included."""
        with anki_session_with_addon_data.profile_loaded():
            # Create 4-level hierarchy
            deck1_id = create_anki_deck("Level1")
            deck2_id = create_anki_deck("Level1::Level2")
            deck3_id = create_anki_deck("Level1::Level2::Level3")
            deck4_id = create_anki_deck("Level1::Level2::Level3::Level4")

            # Create notes at each level
            note1 = add_anki_note(anki_did=deck1_id)
            note2 = add_anki_note(anki_did=deck2_id)
            note3 = add_anki_note(anki_did=deck3_id)
            note4 = add_anki_note(anki_did=deck4_id)

            # Get all note IDs from top level
            nids = note_ids_in_deck_hierarchy(deck1_id)

            assert set(nids) == {note1.id, note2.id, note3.id, note4.id}

    @pytest.mark.parametrize(
        "include_filtered,expected_count",
        [
            (True, 1),  # include_filtered=True should include the note
            (False, 0),  # include_filtered=False should exclude the note
        ],
    )
    def test_include_filtered_parameter(
        self,
        anki_session_with_addon_data: AnkiSession,
        add_anki_note: AddAnkiNote,
        include_filtered: bool,
        expected_count: int,
    ):
        """Test include_filtered parameter with notes in filtered decks."""
        with anki_session_with_addon_data.profile_loaded():
            mw = anki_session_with_addon_data.mw

            # Create regular deck
            regular_deck_id = create_anki_deck("Regular")

            # Create note in regular deck
            note = add_anki_note(anki_did=regular_deck_id)

            # Create filtered deck and move card there
            self._create_filtered_deck_for_search(mw, "Filtered", "deck:Regular")

            # Verify card is now in filtered deck with odid set
            card = mw.col.get_card(note.cards()[0].id)
            assert card.odid == regular_deck_id

            # Get note IDs with the specified include_filtered parameter
            nids = note_ids_in_deck_hierarchy(regular_deck_id, include_filtered=include_filtered)

            # Verify expected result
            if expected_count == 1:
                assert set(nids) == {note.id}
            else:
                assert set(nids) == set()

    def test_empty_deck_hierarchy(
        self,
        anki_session_with_addon_data: AnkiSession,
    ):
        """Test empty deck hierarchy returns empty list."""
        with anki_session_with_addon_data.profile_loaded():
            # Create empty deck
            deck_id = create_anki_deck("Empty")

            # Get note IDs
            nids = note_ids_in_deck_hierarchy(deck_id)

            assert set(nids) == set()


class TestCheckUserFeatureAccess:
    """Tests for check_user_feature_access function."""

    FEATURE_KEY = "test_feature"

    def _mock_get_user_details(self, mocker, return_value=None, side_effect=None):
        """Helper method to mock AnkiHubClient.get_user_details."""
        return mocker.patch.object(
            AnkiHubClient,
            "get_user_details",
            return_value=return_value,
            side_effect=side_effect,
        )

    def test_with_access_granted(self, qtbot: QtBot, mocker: MockerFixture):
        """Test that on_access_granted callback is called when user has access."""
        # Mock the client to return user details with access granted
        user_details = {
            self.FEATURE_KEY: True,
        }
        self._mock_get_user_details(mocker, return_value=user_details)

        # Call check_user_feature_access and wait for the callback to be invoked
        with qtbot.wait_callback() as on_access_granted:
            check_user_feature_access(
                feature_key=self.FEATURE_KEY,
                on_access_granted=on_access_granted,
                parent=aqt.mw,
            )

        # Assert callback was called with the correct user details
        on_access_granted.assert_called_with(user_details)

    def test_with_access_denied_and_callback(self, qtbot: QtBot, mocker: MockerFixture):
        """Test that on_access_denied callback is called when user doesn't have access."""
        # Mock the client to return user details with access denied
        user_details = {
            self.FEATURE_KEY: False,
        }
        self._mock_get_user_details(mocker, return_value=user_details)

        # Track both callbacks
        on_access_granted_mock = Mock()

        # Call check_user_feature_access and wait for on_access_denied to be invoked
        with qtbot.wait_callback() as on_access_denied:
            check_user_feature_access(
                feature_key=self.FEATURE_KEY,
                on_access_granted=on_access_granted_mock,
                on_access_denied=on_access_denied,
                parent=aqt.mw,
            )

        # Assert on_access_denied was called with the correct user details
        on_access_denied.assert_called_with(user_details)
        # Assert on_access_granted was not called
        on_access_granted_mock.assert_not_called()

    def test_with_access_denied_no_callback(self, qtbot: QtBot, mocker: MockerFixture):
        """Test that no error occurs when access is denied and on_access_denied is None."""
        # Mock the client to return user details with access denied
        user_details = {
            self.FEATURE_KEY: False,
        }
        self._mock_get_user_details(mocker, return_value=user_details)

        # Track the on_access_granted callback
        on_access_granted_mock = Mock()

        # Call check_user_feature_access with no on_access_denied callback
        check_user_feature_access(
            feature_key=self.FEATURE_KEY,
            on_access_granted=on_access_granted_mock,
            on_access_denied=None,
            parent=aqt.mw,
        )

        # Wait for the operation to complete
        qtbot.wait(500)

        # Assert on_access_granted was not called
        on_access_granted_mock.assert_not_called()

    def test_with_failure_and_callback(self, qtbot: QtBot, mocker: MockerFixture):
        """Test that on_failure callback is called when fetching user details fails."""
        # Mock the client to raise an exception
        test_exception = Exception("Failed to fetch user details")
        self._mock_get_user_details(mocker, side_effect=test_exception)

        # Track the callbacks
        on_access_granted_mock = Mock()
        on_access_denied_mock = Mock()

        # Call check_user_feature_access and wait for on_failure to be invoked
        with qtbot.wait_callback() as on_failure:
            check_user_feature_access(
                feature_key=self.FEATURE_KEY,
                on_access_granted=on_access_granted_mock,
                on_access_denied=on_access_denied_mock,
                on_failure=on_failure,
                parent=aqt.mw,
            )

        # Assert on_failure was called with the exception
        on_failure.assert_called_with(test_exception)
        # Assert other callbacks were not called
        on_access_granted_mock.assert_not_called()
        on_access_denied_mock.assert_not_called()

    def test_with_failure_and_no_failure_callback(self, qtbot: QtBot, mocker: MockerFixture):
        """Test that exception is raised when fetching fails and on_failure is None."""
        # Mock the client to raise an exception
        test_exception = Exception("Failed to fetch user details")
        self._mock_get_user_details(mocker, side_effect=test_exception)

        # Track the callbacks
        on_access_granted_mock = Mock()
        on_access_denied_mock = Mock()

        # Capture exceptions raised in Qt event loop
        with qtbot.capture_exceptions() as exceptions:
            # Call check_user_feature_access with no on_failure callback
            check_user_feature_access(
                feature_key=self.FEATURE_KEY,
                on_access_granted=on_access_granted_mock,
                on_access_denied=on_access_denied_mock,
                on_failure=None,
                parent=aqt.mw,
            )

            # Wait for the exception to be raised
            qtbot.wait_until(lambda: len(exceptions) > 0)

        # Assert the exception was raised
        assert len(exceptions) == 1
        assert exceptions[0][1] == test_exception
        # Assert other callbacks were not called
        on_access_granted_mock.assert_not_called()
        on_access_denied_mock.assert_not_called()

    def test_with_use_cached_and_cached_data_available(self, qtbot: QtBot, mocker: MockerFixture):
        """Test that use_cached=True uses cached data without making a server request."""
        # Set up cached user details in config
        cached_user_details = {
            self.FEATURE_KEY: True,
            "username": "testuser",
        }
        config.set_user_details(cached_user_details)

        # Mock the client (should not be called)
        mock_get_user_details = self._mock_get_user_details(mocker, return_value={})

        # Call check_user_feature_access with use_cached=True
        with qtbot.wait_callback() as on_access_granted:
            check_user_feature_access(
                feature_key=self.FEATURE_KEY,
                on_access_granted=on_access_granted,
                parent=aqt.mw,
                use_cached=True,
            )

        # Assert callback was called immediately with cached data
        on_access_granted.assert_called_with(cached_user_details)
        # Assert the client was NOT called (offline support)
        mock_get_user_details.assert_not_called()

    def test_with_use_cached_and_no_cached_data(self, qtbot: QtBot, mocker: MockerFixture):
        """Test that use_cached=True falls back to fetch when cache is empty."""
        # Clear any cached data
        config.set_user_details({})

        # Mock the client to return fresh user details
        fresh_user_details = {
            self.FEATURE_KEY: True,
            "username": "newuser",
        }
        self._mock_get_user_details(mocker, return_value=fresh_user_details)

        # Call check_user_feature_access with use_cached=True but no cache available
        with qtbot.wait_callback() as on_access_granted:
            check_user_feature_access(
                feature_key=self.FEATURE_KEY,
                on_access_granted=on_access_granted,
                parent=aqt.mw,
                use_cached=True,
            )

        # Assert callback was called with fresh data (fetched from server)
        on_access_granted.assert_called_with(fresh_user_details)

    def test_with_use_cached_and_access_denied(self, qtbot: QtBot, mocker: MockerFixture):
        """Test that use_cached=True respects access denial from cached data."""
        # Set up cached user details with access denied
        cached_user_details = {
            self.FEATURE_KEY: False,
        }
        config.set_user_details(cached_user_details)

        # Mock the client (should not be called)
        self._mock_get_user_details(mocker, return_value={})

        # Track callbacks
        on_access_granted_mock = Mock()

        # Call check_user_feature_access with use_cached=True
        with qtbot.wait_callback() as on_access_denied:
            check_user_feature_access(
                feature_key=self.FEATURE_KEY,
                on_access_granted=on_access_granted_mock,
                on_access_denied=on_access_denied,
                parent=aqt.mw,
                use_cached=True,
            )

        # Assert on_access_denied was called
        on_access_denied.assert_called_with(cached_user_details)
        # Assert on_access_granted was not called
        on_access_granted_mock.assert_not_called()


class TestPromptForOnboardingTutorial:
    def test_sets_onboarding_tutorial_pending_to_true(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Test that prompt_for_onboarding_tutorial sets onboarding_tutorial_pending to True."""
        from ankihub.gui import tutorial

        with anki_session_with_addon_data.profile_loaded():
            config.set_onboarding_tutorial_pending(False)
            mocker.patch.object(tutorial, "active_tutorial", None)
            mocker.patch.object(tutorial, "inject_tutorial_assets")
            tutorial.prompt_for_onboarding_tutorial()

            assert config.onboarding_tutorial_pending() is True

    def test_injects_assets(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Test that assets are injected when proceeding."""

        from ankihub.gui import tutorial

        with anki_session_with_addon_data.profile_loaded():
            config.set_onboarding_tutorial_pending(False)
            mocker.patch.object(tutorial, "active_tutorial", None)
            mock_inject = mocker.patch.object(tutorial, "inject_tutorial_assets")
            tutorial.prompt_for_onboarding_tutorial()

            mock_inject.assert_called()

    def test_show_onboarding_prompt_if_first_sync_calls_prompt(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Test that _show_onboarding_prompt_if_first_sync calls prompt when last_deck_sync is None."""
        from ankihub.gui.operations.ankihub_sync import _show_onboarding_prompt_if_first_sync

        with anki_session_with_addon_data.profile_loaded():
            config.set_onboarding_tutorial_show_on_sync(True)
            mocker.patch.object(config, "last_deck_sync", return_value=None)
            mock_prompt = mocker.patch("ankihub.gui.tutorial.prompt_for_onboarding_tutorial")
            mock_update = mocker.patch.object(config, "update_last_deck_sync")

            _show_onboarding_prompt_if_first_sync()

            mock_prompt.assert_called_once()
            mock_update.assert_called_once()

    def test_show_onboarding_prompt_if_first_sync_skips_when_not_first_sync(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Test that _show_onboarding_prompt_if_first_sync does NOT call prompt when last_deck_sync exists."""
        from ankihub.gui.operations.ankihub_sync import _show_onboarding_prompt_if_first_sync

        with anki_session_with_addon_data.profile_loaded():
            config.set_onboarding_tutorial_show_on_sync(True)
            mocker.patch.object(config, "last_deck_sync", return_value=datetime.now())
            mock_prompt = mocker.patch("ankihub.gui.tutorial.prompt_for_onboarding_tutorial")

            _show_onboarding_prompt_if_first_sync()

            mock_prompt.assert_not_called()

    def test_show_onboarding_prompt_if_first_sync_skips_when_show_on_sync_false(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Test that _show_onboarding_prompt_if_first_sync does NOT call prompt when already shown after login."""
        from ankihub.gui.operations.ankihub_sync import _show_onboarding_prompt_if_first_sync

        with anki_session_with_addon_data.profile_loaded():
            config.set_onboarding_tutorial_show_on_sync(False)
            mocker.patch.object(config, "last_deck_sync", return_value=None)
            mock_prompt = mocker.patch("ankihub.gui.tutorial.prompt_for_onboarding_tutorial")
            mock_update = mocker.patch.object(config, "update_last_deck_sync")

            _show_onboarding_prompt_if_first_sync()

            mock_prompt.assert_not_called()
            mock_update.assert_not_called()

    def test_maybe_show_onboarding_tutorial_after_login_calls_prompt_and_disables_sync_prompt(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """After login, prompt runs when there was no prior deck sync; sync-time prompt is then disabled."""
        with anki_session_with_addon_data.profile_loaded():
            config.set_onboarding_tutorial_show_on_sync(True)
            mocker.patch.object(config, "last_deck_sync", return_value=None)
            mock_prompt = mocker.patch("ankihub.gui.menu.prompt_for_onboarding_tutorial")

            _maybe_show_onboarding_tutorial_after_login()

            mock_prompt.assert_called_once()
            assert config.onboarding_tutorial_show_on_sync() is False

    def test_maybe_show_onboarding_tutorial_after_login_skips_when_last_deck_sync_exists(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """If the profile already has a last deck sync time, do not prompt or change sync prompt flag."""
        with anki_session_with_addon_data.profile_loaded():
            config.set_onboarding_tutorial_show_on_sync(True)
            mocker.patch.object(config, "last_deck_sync", return_value=datetime.now())
            mock_prompt = mocker.patch("ankihub.gui.menu.prompt_for_onboarding_tutorial")

            _maybe_show_onboarding_tutorial_after_login()

            mock_prompt.assert_not_called()
            assert config.onboarding_tutorial_show_on_sync() is True

    def test_maybe_show_onboarding_tutorial_after_login_removes_itself_from_refresh_callbacks(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """The callback must fire only once per session so dismissing 'Maybe later' is final.

        Subsequent user-state refreshes (periodic timer, post-sync, etc.) should not
        re-show the prompt while ``last_deck_sync`` is still ``None``.
        """
        from ankihub.user_state import (
            _state,
            add_user_state_refreshed_callback,
            remove_user_state_refreshed_callback,
        )

        with anki_session_with_addon_data.profile_loaded():
            config.set_onboarding_tutorial_show_on_sync(True)
            mocker.patch.object(config, "last_deck_sync", return_value=None)
            mocker.patch("ankihub.gui.menu.prompt_for_onboarding_tutorial")

            add_user_state_refreshed_callback(_maybe_show_onboarding_tutorial_after_login)
            try:
                assert _maybe_show_onboarding_tutorial_after_login in _state.user_state_refreshed_callbacks

                _maybe_show_onboarding_tutorial_after_login()

                assert _maybe_show_onboarding_tutorial_after_login not in _state.user_state_refreshed_callbacks
            finally:
                remove_user_state_refreshed_callback(_maybe_show_onboarding_tutorial_after_login)


class TestSubscribeToIntroDeck:
    @pytest.mark.qt_no_exception_capture
    @pytest.mark.parametrize(
        "is_first_sync, intro_deck_already_configured, expected_subscribe_called",
        [
            (True, False, True),
            (False, False, False),
            (True, True, False),
            (False, True, False),
        ],
    )
    def test_subscribe_to_intro_deck_conditions(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        mock_client_methods_called_during_ankihub_sync: None,
        install_ah_deck: InstallAHDeck,
        is_first_sync: bool,
        intro_deck_already_configured: bool,
        expected_subscribe_called: bool,
    ):
        """Test that subscribe_to_intro_deck is called only when all conditions are met."""
        with anki_session_with_addon_data.profile_loaded():
            config.save_token("test_token")
            mocker.patch.object(
                config,
                "last_deck_sync",
                return_value=None if is_first_sync else datetime.now(),
            )
            if intro_deck_already_configured:
                install_ah_deck(ah_did=config.intro_deck_id)
            subscribe_mock = mocker.patch.object(AnkiHubClient, "subscribe_to_deck")
            mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[])
            with qtbot.wait_callback() as callback:
                ankihub_sync.sync_with_ankihub(on_done=callback)

            if expected_subscribe_called:
                subscribe_mock.assert_called_once_with(config.intro_deck_id)
            else:
                subscribe_mock.assert_not_called()

    @pytest.mark.qt_no_exception_capture
    def test_subscribe_to_intro_deck_failure_is_propagated(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        mock_client_methods_called_during_ankihub_sync: None,
    ):
        """Test that exceptions from subscribe_to_deck are properly propagated."""
        with anki_session_with_addon_data.profile_loaded():
            config.save_token("test_token")
            mocker.patch.object(config, "last_deck_sync", return_value=None)
            error_message = "Test subscription error"
            mocker.patch.object(
                AnkiHubClient,
                "subscribe_to_deck",
                side_effect=Exception(error_message),
            )
            with qtbot.wait_callback() as callback:
                ankihub_sync.sync_with_ankihub(on_done=callback)

            future: Future = callback.kwargs.get("future") or callback.args[0]
            with pytest.raises(Exception, match=error_message):
                future.result()

    @pytest.mark.qt_no_exception_capture
    def test_subscribe_to_intro_deck_success_continues_sync(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
        qtbot: QtBot,
        mock_client_methods_called_during_ankihub_sync: None,
    ):
        """Test that after successful intro deck subscription, sync continues normally."""
        with anki_session_with_addon_data.profile_loaded():
            config.save_token("test_token")
            mocker.patch.object(config, "last_deck_sync", return_value=None)
            subscribe_mock = mocker.patch.object(AnkiHubClient, "subscribe_to_deck")
            get_subscriptions_mock = mocker.patch.object(AnkiHubClient, "get_deck_subscriptions", return_value=[])
            with qtbot.wait_callback() as callback:
                ankihub_sync.sync_with_ankihub(on_done=callback)

            future: Future = callback.kwargs.get("future") or callback.args[0]
            future.result()
            subscribe_mock.assert_called_once_with(config.intro_deck_id)
            get_subscriptions_mock.assert_called_once()


class TestPromptForStepDeckTutorial:
    def test_sets_step_deck_tutorial_pending_to_true(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Test that prompt_for_step_deck_tutorial sets step_deck_tutorial_pending to True."""
        from ankihub.gui import tutorial

        with anki_session_with_addon_data.profile_loaded():
            config.set_step_deck_tutorial_pending(False)
            mocker.patch.object(tutorial, "active_tutorial", None)
            mocker.patch.object(config, "deck_config", return_value=Mock())
            mocker.patch.object(tutorial, "inject_tutorial_assets")
            tutorial.prompt_for_step_deck_tutorial()

            assert config.step_deck_tutorial_pending() is True

    def test_returns_early_when_step_deck_is_not_installed(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Test that function returns early when the AnKing deck is not installed."""
        from ankihub.gui import tutorial

        with anki_session_with_addon_data.profile_loaded():
            config.set_step_deck_tutorial_pending(False)
            mocker.patch.object(tutorial, "active_tutorial", None)
            mocker.patch.object(config, "deck_config", return_value=None)
            mock_inject = mocker.patch.object(tutorial, "inject_tutorial_assets")
            tutorial.prompt_for_step_deck_tutorial()

            mock_inject.assert_not_called()

    def test_injects_assets(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Test that assets are injected when proceeding."""
        from ankihub.gui import tutorial

        with anki_session_with_addon_data.profile_loaded():
            config.set_step_deck_tutorial_pending(False)
            mocker.patch.object(tutorial, "active_tutorial", None)
            mocker.patch.object(config, "deck_config", return_value=Mock())
            mock_inject = mocker.patch.object(tutorial, "inject_tutorial_assets")
            tutorial.prompt_for_step_deck_tutorial()

            mock_inject.assert_called()

    def test_sets_show_step_deck_tutorial_to_false(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Test that prompt_for_step_deck_tutorial sets show_step_deck_tutorial to False."""
        from ankihub.gui import tutorial

        with anki_session_with_addon_data.profile_loaded():
            config.set_show_step_deck_tutorial(True)
            config.set_step_deck_tutorial_pending(False)
            mocker.patch.object(tutorial, "active_tutorial", None)
            mocker.patch.object(config, "deck_config", return_value=Mock())
            mocker.patch.object(tutorial, "inject_tutorial_assets")
            tutorial.prompt_for_step_deck_tutorial()

            assert config.show_step_deck_tutorial() is False


class TestStepDeckTutorial:
    def test_init_raises_when_anking_deck_not_installed(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Test that StepDeckTutorial.__init__ raises when AnKing deck is not installed."""
        from ankihub.gui.tutorial import StepDeckTutorial

        with anki_session_with_addon_data.profile_loaded():
            mocker.patch.object(config, "deck_config", return_value=None)

            with pytest.raises(AssertionError):
                StepDeckTutorial()

    def test_get_smart_search_button_target_returns_none_when_button_missing(
        self,
        anki_session_with_addon_data: AnkiSession,
    ):
        """Regression: tutorial target helper should handle missing Smart Search button."""
        from ankihub.gui.tutorial import StepDeckTutorial

        with anki_session_with_addon_data.profile_loaded():
            tutorial = StepDeckTutorial.__new__(StepDeckTutorial)
            browser = Mock(sidebar=Mock())
            browser.findChild.return_value = None
            tutorial._browser = browser

            assert tutorial._get_smart_search_button_target() is None

    def test_get_smart_search_button_target_uses_live_browser(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Regression: target helper should resolve from the live Browser reference."""
        from ankihub.gui import tutorial as tutorial_module
        from ankihub.gui.overlay_dialog import OverlayTarget
        from ankihub.gui.tutorial import StepDeckTutorial

        with anki_session_with_addon_data.profile_loaded():
            tutorial = StepDeckTutorial.__new__(StepDeckTutorial)
            live_browser = Mock(sidebar=Mock())
            smart_search_button = Mock(spec=QToolButton)
            live_browser.findChild.return_value = smart_search_button
            tutorial._browser = None
            mocker.patch.object(tutorial, "_get_live_browser", return_value=live_browser)
            mocker.patch.object(tutorial_module.sip, "isdeleted", return_value=False)

            target = tutorial._get_smart_search_button_target()

            assert isinstance(target, OverlayTarget)
            assert target.parent is live_browser.sidebar
            assert target.element is smart_search_button

    def test_hook_browser_startup_does_not_crash_when_browser_missing(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Regression: startup callback should stop startup state when browser is unavailable."""
        from ankihub.gui import tutorial as tutorial_module
        from ankihub.gui.tutorial import StepDeckTutorial

        with anki_session_with_addon_data.profile_loaded():
            tutorial = StepDeckTutorial.__new__(StepDeckTutorial)
            deck_config = type("DeckConfig", (), {})()
            deck_config.name = "AnKing"
            deck_config.anki_id = 123
            tutorial._anking_deck_config = deck_config
            tutorial._browser = None
            tutorial._browser_closed_by_us = False
            tutorial._pending_browser_startup_completion = False

            captured_wrappers: dict[str, Callable[..., None]] = {}

            def fake_wrap_method(klass: Any, method_name: str, new: Any, pos: str = "after") -> Callable[[], None]:
                captured_wrappers[method_name] = new
                return lambda: None

            class ImmediateDebouncedCall:
                def __init__(self, callback: Callable[..., None], delay_ms: int) -> None:
                    self._callback = callback

                def schedule(self, parent: Any, *args: Any, **kwargs: Any) -> None:
                    self._callback(*args, **kwargs)

            mocker.patch.object(tutorial_module, "wrap_method", side_effect=fake_wrap_method)
            mocker.patch.object(tutorial_module, "DebouncedDelayedCall", ImmediateDebouncedCall)
            mocker.patch.object(tutorial_module.aqt.mw.taskman, "run_on_main", side_effect=lambda cb: cb())
            mocker.patch.object(tutorial_module.aqt.mw.col, "build_search_string", return_value="deck:AnKing")
            mocker.patch.object(tutorial_module, "active_tutorial", tutorial)
            tutorial._pending_browser_startup_completion = True

            tutorial.hook_browser_startup(Mock())

            def old(*, root: SidebarItem) -> None:
                return None

            root = Mock(children=[])
            captured_wrappers["_deck_tree"](_old=old, root=root)
            assert tutorial._pending_browser_startup_completion is False

    def test_hook_browser_startup_does_not_crash_when_step_deck_missing(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Regression: transient missing deck node should reset sidebar search and raise."""
        from ankihub.gui import tutorial as tutorial_module
        from ankihub.gui.tutorial import StepDeckTutorial

        with anki_session_with_addon_data.profile_loaded():
            tutorial = StepDeckTutorial.__new__(StepDeckTutorial)
            deck_config = type("DeckConfig", (), {})()
            deck_config.name = "AnKing"
            deck_config.anki_id = 123
            tutorial._anking_deck_config = deck_config
            tutorial._browser_closed_by_us = False
            tutorial._pending_browser_startup_completion = False

            sidebar_model = Mock(root=Mock(children=[]))
            sidebar = Mock()
            sidebar.model.return_value = sidebar_model
            tutorial._browser = Mock(sidebar=sidebar)

            captured_wrappers: dict[str, Callable[..., None]] = {}

            def fake_wrap_method(klass: Any, method_name: str, new: Any, pos: str = "after") -> Callable[[], None]:
                captured_wrappers[method_name] = new
                return lambda: None

            class ImmediateDebouncedCall:
                def __init__(self, callback: Callable[..., None], delay_ms: int) -> None:
                    self._callback = callback

                def schedule(self, parent: Any, *args: Any, **kwargs: Any) -> None:
                    self._callback(*args, **kwargs)

            mocker.patch.object(tutorial_module, "wrap_method", side_effect=fake_wrap_method)
            mocker.patch.object(tutorial_module, "DebouncedDelayedCall", ImmediateDebouncedCall)
            mocker.patch.object(tutorial_module.aqt.mw.taskman, "run_on_main", side_effect=lambda cb: cb())
            mocker.patch.object(tutorial_module.aqt.mw.col, "build_search_string", return_value="deck:AnKing")
            mocker.patch.object(tutorial_module, "active_tutorial", tutorial)
            tutorial._pending_browser_startup_completion = True
            mocker.patch.object(
                tutorial,
                "_find_step_deck_sidebar_item",
                side_effect=RuntimeError("Sidebar item for Step deck not found"),
            )

            tutorial.hook_browser_startup(Mock())

            def old(*, root: SidebarItem) -> None:
                return None

            root = Mock(children=[])
            with pytest.raises(RuntimeError, match="Sidebar item for Step deck not found"):
                captured_wrappers["_deck_tree"](_old=old, root=root)
            sidebar.search_for.assert_any_call("")
            assert tutorial._pending_browser_startup_completion is False

    def test_hook_browser_startup_calls_on_done_for_reused_browser(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Regression: reused Browser should trigger startup completion path."""
        from ankihub.gui import tutorial as tutorial_module
        from ankihub.gui.tutorial import StepDeckTutorial

        with anki_session_with_addon_data.profile_loaded():
            tutorial = StepDeckTutorial.__new__(StepDeckTutorial)
            deck_config = type("DeckConfig", (), {})()
            deck_config.name = "AnKing"
            deck_config.anki_id = 123
            tutorial._anking_deck_config = deck_config
            tutorial._browser_closed_by_us = False
            tutorial._pending_browser_startup_completion = True

            sidebar_model = Mock(root=Mock(children=[]))
            sidebar = Mock()
            sidebar.model.return_value = sidebar_model
            browser = Mock(sidebar=sidebar)
            tutorial._browser = browser

            captured_wrappers: dict[str, Callable[..., None]] = {}

            def fake_wrap_method(klass: Any, method_name: str, new: Any, pos: str = "after") -> Callable[[], None]:
                captured_wrappers[method_name] = new
                return lambda: None

            class ImmediateDebouncedCall:
                def __init__(self, callback: Callable[..., None], delay_ms: int) -> None:
                    self._callback = callback

                def schedule(self, parent: Any, *args: Any, **kwargs: Any) -> None:
                    self._callback(*args, **kwargs)

            on_done = Mock()
            step_sidebar_item = Mock(search_node=Mock())

            mocker.patch.object(tutorial_module, "wrap_method", side_effect=fake_wrap_method)
            mocker.patch.object(tutorial_module, "DebouncedDelayedCall", ImmediateDebouncedCall)
            mocker.patch.object(tutorial_module.aqt.mw.taskman, "run_on_main", side_effect=lambda cb: cb())
            mocker.patch.object(tutorial_module.aqt.mw.col, "build_search_string", return_value="deck:AnKing")
            mocker.patch.object(tutorial_module, "active_tutorial", tutorial)
            mocker.patch.object(tutorial, "_find_step_deck_sidebar_item", return_value=step_sidebar_item)

            tutorial.hook_browser_startup(on_done)

            def old(*, root: SidebarItem) -> None:
                return None

            root = Mock(children=[])
            captured_wrappers["_deck_tree"](_old=old, root=root)

            on_done.assert_called_once()
            assert tutorial._pending_browser_startup_completion is False

    def test_open_browser_marks_pending_completion_and_refreshes_sidebar(
        self,
        anki_session_with_addon_data: AnkiSession,
        mocker: MockerFixture,
    ):
        """Regression: opening an already-open Browser should request startup completion."""
        from ankihub.gui import tutorial as tutorial_module
        from ankihub.gui.tutorial import StepDeckTutorial

        with anki_session_with_addon_data.profile_loaded():
            tutorial = StepDeckTutorial.__new__(StepDeckTutorial)
            tutorial._pending_browser_startup_completion = False
            browser = Mock(sidebar=Mock())

            mocker.patch.object(tutorial_module.aqt.dialogs, "open")
            mocker.patch.object(tutorial, "_get_live_browser", return_value=browser)

            tutorial._open_browser_and_move_to_next_step(Mock())

            assert tutorial._pending_browser_startup_completion is True
            browser.sidebar.refresh.assert_called_once()
