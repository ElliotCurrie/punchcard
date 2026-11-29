"""Tracking UI: reads Tracker state and forwards user intents to Application."""
import asyncio
from nicegui import ui
from .layout import window_layout, open_view, format_elapsed

class Widget:
    def __init__(self, desktop, tracker, jira, settings, connectivity, *, on_toggle_tracking,
                 on_choose_tracking_issue, on_choose_meeting_issue):
        self.desktop = desktop
        self.tracker = tracker
        self.jira = jira
        self.settings = settings
        self.connectivity = connectivity
        self.on_toggle_tracking = on_toggle_tracking
        self.on_choose_tracking_issue = on_choose_tracking_issue
        self.on_choose_meeting_issue = on_choose_meeting_issue
        self._revision = 0

    def invalidate(self, *_args) -> None:
        """Record a new view revision without touching NiceGUI from a worker thread."""
        self._revision += 1

    def register_page(self) -> None:
        # Each NiceGUI route builds controls for its own browser connection.
        @ui.page('/')
        def render_widget():
            with window_layout(
                self.desktop, 'widget', 'PUNCHCARD', padding=12, status=True
            ) as (status_badge, connectivity_badge):

                connection_seen = {'status': None}

                def refresh_connectivity_display():
                    status = self.connectivity.status()
                    if status == connection_seen['status']:
                        return
                    labels = {
                        'online': ('Online', 'positive'),
                        'offline': ('Offline', 'negative'),
                        'limited': ('Limited', 'warning'),
                        'checking': ('Checking', 'grey'),
                        'not_configured': ('Not connected', 'grey'),
                    }
                    label, color = labels[status]
                    connectivity_badge.set_text(label)
                    connectivity_badge.props(f'color={color}')
                    connection_seen['status'] = status

                refresh_connectivity_display()

                # Activity identity and Jira association share one layout for
                # ticket work, Teams meetings and the paused state. Selecting a
                # different issue still has mode-specific application semantics.
                ui.label('Current activity').classes(
                    'text-caption text-grey-7')
                activity_title = ui.label('Not tracking').classes(
                    'w-full min-w-0 font-medium text-blue-grey-9 '
                    'text-ellipsis overflow-hidden whitespace-nowrap')

                async def choose_issue():
                    active = self.tracker.status()['current']
                    if active and active['kind'] == 'meeting':
                        self.on_choose_meeting_issue(active['id'])
                        return
                    # Use cached issues where possible; refresh when empty.
                    if self.jira.list_tickets() or self.connectivity.status('jira') == 'offline':
                        self.on_choose_tracking_issue()
                        return

                    choose_button.disable()
                    choose_button.props('loading')
                    try:
                        issues = await asyncio.to_thread(self.jira.refresh_tickets)
                        assigned = sum(bool(t['assigned']) for t in issues)
                        if not assigned:
                            ui.notify('No unfinished assigned issues found', type='warning')
                    except ConnectionError:
                        ui.notify('Jira unavailable. Showing cached issues.', type='warning')
                    except Exception as exc:
                        ui.notify(f'Could not fetch Jira issues: {exc}', type='negative')
                    finally:
                        choose_button.props(remove='loading')
                        choose_button.enable()
                    # A failed refresh must never prevent access to the offline picker.
                    self.on_choose_tracking_issue()

                # The pencil alone opens Jira selection; issue details are
                # informational, not another clickable surface. This same
                # control serves tracking, meetings, and the paused state.
                with ui.row().classes('w-full items-center no-wrap gap-3').style(
                    'min-height: 36px; padding: 0 2px;'
                ):
                    choose_button = ui.button(icon='edit', on_click=choose_issue).props(
                        'round dense unelevated color=primary'
                    ).classes('shrink-0').style('width: 32px; height: 32px;')
                    choose_button.tooltip('Choose or change Jira issue')
                    association_label = ui.label('Choose Jira issue').classes(
                        'min-w-0 flex-1 text-left text-sm text-blue-grey-9 '
                        'text-ellipsis overflow-hidden whitespace-nowrap')

                time_label = ui.label('00:00:00').classes('text-3xl font-semibold text-blue-grey-9').style(
                    'font-family: "Segoe UI", Arial, sans-serif; font-variant-numeric: tabular-nums; letter-spacing: 0;')

                # Keep Jira summaries cached between timer ticks; refresh when
                # the association changes or the Jira cache announces a revision.
                issue_display = {'key': None, 'revision': None, 'summary': None}

                def meeting_issue_text(key: str) -> str:
                    if key != issue_display['key'] or self._revision != issue_display['revision']:
                        record = self.jira.get_ticket(key)
                        summary = (record or {}).get('title') or ''
                        issue_display.update(key=key, revision=self._revision, summary=summary)
                    summary = issue_display['summary']
                    return f'{key} · {summary}' if summary else key

                def refresh_tracking_display():
                    s = self.tracker.status()
                    active = s['current']
                    is_tracking = active is not None
                    if button_state['tracking'] != is_tracking:
                        track_button.set_icon('stop' if is_tracking else 'play_arrow')
                        track_button.props('color=negative' if is_tracking else 'color=positive')
                        button_state['tracking'] = is_tracking
                    if button_state['notes_enabled'] != is_tracking:
                        note_button.enable() if is_tracking else note_button.disable()
                        button_state['notes_enabled'] = is_tracking
                    has_note = bool(active and active.get('note'))
                    if button_state['has_note'] != has_note:
                        note_button.set_icon('edit_note' if has_note else 'note_add')
                        button_state['has_note'] = has_note
                    if active:
                        activity_title.set_text(active['title'])
                        if active['kind'] == 'meeting':
                            key = active.get('ticket_key')
                            association_label.set_text(
                                meeting_issue_text(key) if key else 'Choose Jira issue')
                        else:
                            association_label.set_text(active.get('ticket_key') or 'Choose Jira issue')
                        time_label.set_text(format_elapsed(s['elapsed_seconds']))
                        status_badge.set_text('Tracking' if active['kind'] == 'ticket' else 'Meeting')
                        status_badge.props('color=positive' if active['kind'] == 'ticket' else 'color=orange')
                    else:
                        last = self.jira.get_ticket(s['last_ticket']) if s['last_ticket'] else None
                        activity_title.set_text(last['title'] if last else 'Not tracking')
                        association_label.set_text(last['issue_key'] if last else 'Choose Jira issue')
                        time_label.set_text('00:00:00')
                        status_badge.set_text('Paused')
                        status_badge.props('color=grey')

                def pause_resume():
                    if not self.on_toggle_tracking():
                        ui.notify('Choose an unfinished Jira issue first', color='warning')
                    refresh_tracking_display()

                def open_notes():
                    session = self.tracker.status()['current']
                    if not session:
                        ui.notify('Start tracking to add a session note', type='warning')
                        return
                    session_id = session['id']
                    with ui.dialog() as dialog, ui.card().classes('w-96 max-w-full gap-3'):
                        ui.label('Session notes').classes('text-h6')
                        note_input = ui.textarea('Notes', value=session.get('note') or '').props(
                            'outlined autogrow').classes('w-full')

                        def save_note():
                            try:
                                self.tracker.update_active_note(session_id, note_input.value or '')
                            except Exception as exc:
                                ui.notify(str(exc), type='negative')
                                return
                            dialog.close()
                            refresh_tracking_display()
                            ui.notify('Session note saved', type='positive')

                        with ui.row().classes('w-full justify-end gap-2'):
                            ui.button('Cancel', on_click=dialog.close).props('flat')
                            ui.button('Save', on_click=save_note)
                    dialog.open()

                button_state = {'tracking': None, 'notes_enabled': None, 'has_note': None}
                with ui.row().classes('gap-2 w-full items-center'):
                    track_button = ui.button(on_click=pause_resume, icon='play_arrow',
                                             color='positive').props('dense unelevated').classes('flex-1')
                    track_button.tooltip('Start or stop tracking')
                    note_button = ui.button(icon='note_add', on_click=open_notes).props(
                        'dense unelevated').tooltip('Session notes')

                with ui.row().classes('items-center w-full justify-between no-wrap'):
                    ui.button(icon='list_alt', on_click=lambda: open_view(self.desktop, 'timesheet')).props(
                        'flat dense round').tooltip('Timesheet')
                    ui.button(icon='settings', on_click=lambda: open_view(self.desktop, 'settings', reload=True)).props(
                        'flat dense round').tooltip('Settings')
                    ui.button(icon='help_outline', on_click=lambda: open_view(self.desktop, 'guide')).props(
                        'flat dense round').tooltip('User guide')

                # Only show expiry notices on the compact widget when action is near.
                expiry_warning = ui.label('').classes('text-xs text-orange-9 w-full')
                def refresh_expiry_warning():
                    warnings = self.settings.expiring_tokens()
                    expiry_warning.set_text('API token: ' + ' | '.join(warnings) if warnings else '')
                    expiry_warning.set_visibility(bool(warnings))

                refresh_tracking_display()
                refresh_expiry_warning()
                change_seen = {'revision': self._revision}

                def refresh_if_changed():
                    if change_seen['revision'] != self._revision:
                        change_seen['revision'] = self._revision
                        refresh_tracking_display()
                        refresh_expiry_warning()

                ui.timer(0.25, refresh_if_changed)
                ui.timer(1.0, refresh_tracking_display)  # Running clock
                ui.timer(1.0, refresh_connectivity_display)
                ui.timer(60.0, refresh_expiry_warning)
