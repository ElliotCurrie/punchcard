"""Preferences and Connections navigation within the Settings window."""

from nicegui import ui
from .layout import window_layout


class SettingsView:
    def __init__(self, desktop, settings, connections_view, *, on_choose_default_issue):
        self.desktop = desktop
        self.settings = settings
        self.connections_view = connections_view
        self.on_choose_default_issue = on_choose_default_issue

    def register_page(self) -> None:
        @ui.page('/settings')
        def render_settings():
            with window_layout(self.desktop, 'settings', 'PUNCHCARD / SETTINGS',
                               padding=22, scroll_area=True):
                ui.add_css('''
                    /* Integrate navigation and content into one quiet surface. */
                    .pc-settings-scroll {
                        padding: 0 !important;
                    }
                    .pc-settings-scroll .q-scrollarea__content {
                        width: 100%;
                        min-width: 0;
                        padding: 0 !important;
                    }
                    .pc-settings-frame {
                        display: flex;
                        flex-direction: column;
                        gap: 0 !important;
                        width: calc(100% - 76px);
                        min-height: calc(100dvh - 112px);
                        margin: 34px 38px 30px;
                        border: 1px solid #d6dce5;
                        border-radius: 12px;
                        background: #fff;
                        overflow: hidden;
                    }
                    .pc-settings-tabs {
                        width: 100%;
                        flex: 0 0 auto;
                        padding: 0 16px;
                        border-bottom: 1px solid #dee4eb;
                        background: #fff;
                    }
                    .pc-settings-tabs .q-tab {
                        flex: 0 0 auto;
                        min-height: 58px;
                        margin-right: 8px;
                        padding: 0 20px;
                        color: #667589;
                        font-weight: 500;
                    }
                    .pc-settings-tabs .q-tab--active {
                        color: #1976d2;
                        font-weight: 600;
                    }
                    .pc-settings-tabs .q-tab__indicator {
                        height: 3px;
                    }
                    .pc-settings-panels {
                        width: 100%;
                        flex: 1 1 auto;
                        min-height: 0;
                        background: #fff;
                    }
                    .pc-settings-panels .q-tab-panel {
                        padding: 26px 28px !important;
                        background: #fff;
                    }
                    .pc-settings-preference-card {
                        border: 1px solid #dbe1e9 !important;
                        border-radius: 9px !important;
                        box-shadow: none !important;
                        padding: 18px 20px !important;
                    }
                    .pc-settings-frame .pc-settings-expansion {
                        box-shadow: none;
                    }
                    .pc-settings-frame .pc-settings-expansion .q-item:hover {
                        background: #f3f6fa;
                    }
                    @media (max-width: 480px) {
                        .pc-settings-frame {
                            width: calc(100% - 32px);
                            margin: 16px;
                            min-height: calc(100dvh - 80px);
                        }
                        .pc-settings-tabs { padding: 0 8px; }
                        .pc-settings-tabs .q-tab { padding: 0 12px; }
                        .pc-settings-panels .q-tab-panel { padding: 18px 16px !important; }
                    }
                ''')
                with ui.column().classes('pc-settings-frame'):
                    with ui.tabs().props(
                            'no-caps indicator-color=primary align=left'
                    ).classes('pc-settings-tabs') as tabs:
                        preferences_tab = ui.tab('Preferences')
                        connections_tab = ui.tab('Connections')

                    with ui.tab_panels(tabs, value=preferences_tab).classes('pc-settings-panels'):
                        with ui.tab_panel(preferences_tab):
                            self._render_preferences()
                        with ui.tab_panel(connections_tab):
                            self.connections_view.render()

    def _render_preferences(self) -> None:
        with ui.column().classes('w-full gap-3 pt-2'):
            ui.label('Meetings').classes('text-subtitle2 text-blue-grey-9')
            with ui.card().classes('w-full gap-3 pc-settings-preference-card'):
                with ui.row().classes('w-full items-center justify-between gap-2'):
                    with ui.column().classes('gap-1 flex-grow'):
                        ui.label('Default Jira issue').classes('font-medium')
                        default_issue_label = ui.label('').classes(
                            'text-body2 text-grey-7')
                    with ui.row().classes('items-center gap-1 no-wrap'):
                        ui.button(icon='edit', on_click=self.on_choose_default_issue).props(
                            'flat dense round').tooltip('Choose default Jira issue')
                        clear_button = ui.button(icon='link_off').props(
                            'flat dense round').tooltip('Clear default Jira issue')

                ui.label('Automatically assigned to new meetings; individual meetings '
                         'can be changed in the widget or Timesheet.').classes(
                             'text-caption text-grey-7')

                def refresh():
                    key = self.settings.default_meeting_issue()
                    default_issue_label.set_text(key or 'Not configured')
                    clear_button.set_visibility(bool(key))

                def clear_default():
                    self.settings.set_default_meeting_issue(None)
                    refresh()

                clear_button.on('click', clear_default)
                refresh()
                # The shared picker opens in its own window. Reflect its selection
                # when the user returns, including changes made elsewhere.
                ui.timer(1.0, refresh)
