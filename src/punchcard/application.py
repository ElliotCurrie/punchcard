"""PunchCard's composition root: the first file to read to understand the app.

Application creates long-lived objects, connects their notifications, exposes
cross-component user actions, and manages startup/shutdown. Component methods
own the actual behaviour; UI classes own only presentation and selection state.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import date

from fastapi import HTTPException
from fastapi.responses import Response
from nicegui import app as nicegui_app, ui

from .database import Database
from .desktop import Desktop
from .jira import Jira
from .settings import ProjectPaths, Settings
from .teams import TeamsCallMonitor
from .tempo import Tempo
from .timesheet import Timesheet
from .tracker import SessionTracker
from .ui.settings import SettingsView
from .ui.connections import ConnectionsView
from .ui.ticket_picker import TicketPicker
from .ui.timesheet import TimesheetView
from .ui.user_guide import UserGuideView
from .ui.widget import Widget
from .connectivity import Connectivity

LOG = logging.getLogger(__name__)


class Application:
    """Defines what PunchCard consists of and how its objects collaborate."""

    def __init__(self, *, database_path=None, paths: ProjectPaths | None = None):
        # Application objects: authoritative data and operational state.
        self.paths = paths or ProjectPaths()
        self.database = Database(database_path or self.paths.database)
        self.settings = Settings(self.database, paths=self.paths)
        self.jira = Jira(self.settings, self.database)
        self.tempo = Tempo(self.settings, self.database)
        self.connectivity = Connectivity(self.settings)
        self.tracker = SessionTracker(
            self.database, default_meeting_issue=self.settings.default_meeting_issue)
        self.timesheet = Timesheet(self.database)
        self.teams = TeamsCallMonitor(self._on_teams_event)
        self.desktop = Desktop(
            on_pause=lambda: self.tracker.pause('tray_pause'),
            on_windows_locked=self._windows_locked,
            on_windows_unlocked=self._windows_unlocked,
            paths=self.paths,
        )

        # UI objects: presentation and user intent, never business rules.
        self.widget = Widget(
            self.desktop, self.tracker, self.jira, self.settings, self.connectivity,
            on_toggle_tracking=self.toggle_tracking,
            on_choose_tracking_issue=lambda: self.ticket_picker.open_for_tracking(),
            on_choose_meeting_issue=lambda sid: self.ticket_picker.open_for_meeting(sid),
        )
        self.ticket_picker = TicketPicker(
            self.desktop, self.jira, self.connectivity,
            on_start_tracking=self.start_tracking_ticket,
            on_set_default_meeting_issue=self.set_default_meeting_issue,
            on_associate_meeting=self.associate_meeting,
        )
        self.timesheet_view = TimesheetView(
            self.desktop, self.timesheet, self.tempo, self.settings, self.jira,
            on_choose_edit_issue=lambda sid, kind, on_choose: (
                self.ticket_picker.open_for_session_edit(sid, kind, on_choose)),
            on_close_edit_issue=lambda sid, request_version: (
                self.ticket_picker.close_session_edit(sid, request_version)),
        )
        self.connections_view = ConnectionsView(self.settings, self.jira, self.tempo)
        self.settings_view = SettingsView(
            self.desktop, self.settings, self.connections_view,
            on_choose_default_issue=lambda: self.ticket_picker.open_for_default())
        self.user_guide_view = UserGuideView(self.desktop, self.paths.user_guide)

        # The relationships between objects are all declared here.
        self.tracker.on_change.subscribe(self.widget.invalidate)
        self.tracker.on_session_completed.subscribe(self._session_completed)
        self.jira.on_change.subscribe(self.settings.enable_tempo_sync_if_ready)
        self.jira.on_change.subscribe(self.widget.invalidate)
        self.jira.on_change.subscribe(self.ticket_picker.invalidate)
        self.settings.on_change.subscribe(self.widget.invalidate)
        self.settings.on_change.subscribe(self.timesheet_view.invalidate)
        self.timesheet.on_change.subscribe(self.timesheet_view.invalidate)
        self.tempo.on_change.subscribe(self.timesheet_view.invalidate)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._connectivity_task: asyncio.Task | None = None

    # Cross-component user actions; actual state transitions belong to objects.
    def start_tracking_ticket(self, ticket_key: str) -> bool:
        ticket = self.jira.get_ticket(ticket_key)
        if not ticket or ticket['status_category'] == 'done':
            return False
        self.tracker.start_ticket_session(ticket_key, ticket['title'])
        return True

    def _selectable_jira_issue(self, issue_key: str) -> str:
        issue = self.jira.get_ticket(issue_key)
        if not issue or issue.get('status_category') == 'done':
            raise ValueError('This Jira issue is not available. Refresh or choose another issue.')
        return issue['issue_key']

    def set_default_meeting_issue(self, issue_key: str) -> bool:
        self.settings.set_default_meeting_issue(self._selectable_jira_issue(issue_key))
        return True

    def associate_active_meeting(self, session_id: int, issue_key: str | None) -> bool:
        key = self._selectable_jira_issue(issue_key) if issue_key else None
        self.tracker.associate_active_meeting(session_id, key)
        return True

    def associate_meeting(self, session_id: int, issue_key: str | None) -> bool:
        """Route by session identity: picker can stay open after a call ends."""
        key = self._selectable_jira_issue(issue_key) if issue_key else None
        active = self.tracker.status()['current']
        if active and active['id'] == session_id:
            return self.associate_active_meeting(session_id, key)
        self.timesheet.associate_meeting(session_id, key)
        return True

    def toggle_tracking(self) -> bool:
        current = self.tracker.status()
        if current['current'] is not None:
            self.tracker.pause()
            return True
        last_ticket = current['last_ticket']
        return self.start_tracking_ticket(last_ticket) if last_ticket else False

    # Events express consequences; the tracker knows nothing about UI or Tempo.
    def _session_completed(self, _session: dict) -> None:
        self.timesheet.invalidate()
        self._request_tempo_sync()

    def _request_tempo_sync(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.tempo.request_synchronisation)

    def _windows_locked(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.tracker.on_windows_locked)

    def _windows_unlocked(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.tracker.on_windows_unlocked)

    def _on_teams_event(self, event, evidence) -> None:
        """Interpret Teams observations on NiceGUI's event loop, not its polling thread."""
        if self._loop is None:
            return

        def apply():
            if event == 'start':
                self.tracker.on_teams_call_started(evidence.title, evidence.as_metadata())
            elif event == 'update':
                self.tracker.on_teams_call_updated(evidence.title, evidence.as_metadata())
            elif event == 'switch':
                self.tracker.on_teams_call_switched(
                    evidence.title, evidence.as_metadata(), when=evidence.transition_at)
            elif event == 'end':
                self.tracker.on_teams_call_ended()

        self._loop.call_soon_threadsafe(apply)

    async def _monitor_connectivity(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.connectivity.check)
            except Exception:
                LOG.exception('Connectivity check failed')

            await asyncio.sleep(30)

    def register_routes(self) -> None:
        self.widget.register_page()
        self.ticket_picker.register_page()
        self.timesheet_view.register_page()
        self.settings_view.register_page()
        self.user_guide_view.register_page()

        @nicegui_app.get('/exports/sessions.csv')
        def export_sessions(start: date | None = None, end: date | None = None):
            """CSV export for an inclusive local date range, or all when omitted."""
            if (start is None) != (end is None) or (start and end and start > end):
                raise HTTPException(status_code=400, detail='Provide a valid start/end date range')
            filename = (f'punchcard-{start.isoformat()}-to-{end.isoformat()}.csv'
                        if start is not None else 'punchcard.csv')
            return Response(
                content=self.timesheet.export_csv(start, end),
                media_type='text/csv; charset=utf-8',
                headers={'Content-Disposition': f'attachment; filename="{filename}"',
                         'Cache-Control': 'no-store'},
            )

        @nicegui_app.get('/health')
        def health():
            return {'status': 'ok'}

        nicegui_app.on_startup(self.start)
        nicegui_app.on_shutdown(self.stop)

    async def start(self) -> None:
        """Start observers and the Tempo worker once the event loop exists."""
        self._loop = asyncio.get_running_loop()
        # SQLite's after-commit notification is a durable wake-up path. It
        # covers edits made outside Tracker, and missed wakes are retried at startup.
        self.database.set_change_callback(self._request_tempo_sync)
        self.tempo.start()
        self._heartbeat_task = asyncio.create_task(self._heartbeat(), name='PunchCardHeartbeat')
        self._connectivity_task = asyncio.create_task(
            self._monitor_connectivity(),
            name='PunchCardConnectivity',
        )

        if os.name == 'nt':
            self.teams.start()
            self.desktop.start(self._loop)
        else:
            LOG.warning('Windows desktop integration unavailable; open the local NiceGUI URL')

    async def stop(self) -> None:
        self.database.set_change_callback(None)
        self.teams.stop()
        for name in ('_heartbeat_task', '_connectivity_task'):
            task = getattr(self, name)
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                setattr(self, name, None)
        await self.tempo.stop()
        self.tracker.pause('application_exit')
        self.desktop.stop()
        self._loop = None

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(15)
            self.tracker.checkpoint()

    def run(self) -> None:
        logging.basicConfig(level=logging.INFO)
        self.register_routes()
        ui.run(host='127.0.0.1', port=self.desktop.web_port,
               reload=False, show=os.name != 'nt', title='PunchCard')
