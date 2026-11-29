"""Windows-only Teams call detection using the local accessibility tree.

Never reads media, chat transcripts, keystrokes, or Teams credentials.  The
heuristic intentionally requires an in-call Leave/Hang up control AND another
call control.  Teams builds may expose different accessible names; see the
optional diagnostic helper in this file for troubleshooting.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable

LOG = logging.getLogger(__name__)
# Enable optional timing diagnostics with PUNCHCARD_TEAMS_PROFILE=1.
# Normal call detection behaviour is unchanged when diagnostics are disabled.
PROFILE_TEAMS = os.environ.get('PUNCHCARD_TEAMS_PROFILE') == '1'

# Teams ships both a native host and WebView2 child processes.
TEAMS_EXECUTABLES = {'ms-teams.exe', 'teams.exe', 'msteams.exe'}
END_CALL = re.compile(r'^(?:leave(?: (?:meeting|call|now))?|hang\s*up(?: call)?|end call)(?:\s*\(.*\))?$', re.I)
OTHER_CALL = re.compile(
    r'^(?:mute|unmute|microphone|camera|turn (?:on|off) (?:camera|microphone)|'
    r'share(?: screen)?|stop sharing|open (?:meeting )?chat|'
    r'(?:show|view) participants|participants|people|reactions|more actions|'
    r'more options)(?:\b|$)', re.I,
)
SHARE_WINDOW = re.compile(r'(?:share (?:content|screen|window)|present (?:content|screen)|'
                          r'choose (?:a )?(?:screen|window)|screen sharing)', re.I)
SHARE_CONTROLS = re.compile(r'(?:include computer sound|share (?:screen|window|content)|'
                            r'stop sharing|screen [0-9]+|window [0-9]+)', re.I)



@dataclass(frozen=True)
class CallEvidence:
    window_title: str
    process_name: str
    window_handle: int
    controls: tuple[str, ...]
    transition_at: str | None = None

    def as_metadata(self) -> dict:
        return {
            'source': 'windows_ui_automation',
            'window_title': self.window_title,
            'process_name': self.process_name,
            'window_handle': self.window_handle,
            'call_controls': list(self.controls),
        }

    @property
    def title(self) -> str:
        raw = self.window_title.strip()
        if not raw or raw.lower() in ('microsoft teams', 'teams'):
            return 'Teams call'
        # E.g. 'Project stand-up | Microsoft Teams'
        candidate = re.sub(r'\s*[-|–]\s*Microsoft Teams\s*$', '', raw, flags=re.I).strip()
        return candidate or 'Teams call'


def is_call_controls(names: list[str] | tuple[str, ...]) -> bool:
    """Distinguish an active call from Teams chat and a pre-join screen."""
    labels = [n.strip() for n in names if n and n.strip()]
    return any(END_CALL.fullmatch(label) for label in labels) and any(
        OTHER_CALL.match(label) for label in labels
    )


def _teams_processes() -> dict[int, str]:
    """Find Teams processes and up to four descendant generations in one snapshot.

    The previous implementation queried each window's process ancestry separately.
    Using one process snapshot avoids repeating those OS calls for unrelated windows.
    """
    import psutil

    processes = {}
    for process in psutil.process_iter(attrs=['pid', 'ppid', 'name']):
        info = process.info
        if info.get('pid') is not None:
            processes[info['pid']] = (info.get('ppid'), info.get('name') or '')

    roots = {pid for pid, (_, name) in processes.items()
             if name.lower() in TEAMS_EXECUTABLES}
    if not roots:
        return {}

    children = {}
    for pid, (ppid, _) in processes.items():
        children.setdefault(ppid, []).append(pid)

    matched = set(roots)
    frontier = roots
    # Same ancestry limit as the original five-process check: self + four parents.
    for _ in range(4):
        frontier = {child for pid in frontier for child in children.get(pid, ())} - matched
        if not frontier:
            break
        matched.update(frontier)

    return {pid: processes[pid][1] for pid in matched}


def inspect_teams_windows() -> list[tuple[int, str, str, tuple[str, ...]]]:
    """Read Teams window titles and accessible button labels only.

    This can help identify call-control labels that changed after a Teams update.
    Invoked on a COM-initialised Windows thread.
    """
    if os.name != 'nt':
        return []

    import win32gui
    import win32process
    from pywinauto import Desktop

    scan_started = time.perf_counter() if PROFILE_TEAMS else 0.0
    teams_processes = _teams_processes()
    snapshot_ms = (time.perf_counter() - scan_started) * 1000 if PROFILE_TEAMS else 0.0
    candidate_windows: list[tuple[int, str, int]] = []

    def collect(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return
        title = win32gui.GetWindowText(hwnd).strip()
        if not title:
            return
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid in teams_processes:
            candidate_windows.append((hwnd, title, pid))

    win32gui.EnumWindows(collect, None)
    enumerate_ms = (time.perf_counter() - scan_started) * 1000 if PROFILE_TEAMS else 0.0
    uia = Desktop(backend='uia')
    found = []
    descendants_total_ms = 0.0
    labels_total_ms = 0.0
    for hwnd, title, pid in candidate_windows:
        try:
            started = time.perf_counter() if PROFILE_TEAMS else 0.0
            buttons = uia.window(handle=hwnd).descendants(control_type='Button')
            descendants_ms = (time.perf_counter() - started) * 1000 if PROFILE_TEAMS else 0.0
            if PROFILE_TEAMS:
                descendants_total_ms += descendants_ms
                started = time.perf_counter()
            names = tuple(dict.fromkeys(
                name for button in buttons[:150]
                if (name := (button.window_text() or '').strip())
            ))
            if PROFILE_TEAMS:
                labels_ms = (time.perf_counter() - started) * 1000
                labels_total_ms += labels_ms
                LOG.info('Teams UIA window hwnd=%s buttons=%s descendants=%.1fms labels=%.1fms',
                         hwnd, len(buttons), descendants_ms, labels_ms)
            found.append((hwnd, title, teams_processes[pid], names))
        except Exception:
            LOG.debug('Unable to inspect Teams window %s', hwnd, exc_info=True)
    if PROFILE_TEAMS:
        total_ms = (time.perf_counter() - scan_started) * 1000
        LOG.info('Teams scan candidates=%s inspected=%s enumerate=%.1fms '
                 '(snapshot=%.1fms windows=%.1fms) descendants=%.1fms '
                 'labels=%.1fms total=%.1fms', len(candidate_windows), len(found),
                 enumerate_ms, snapshot_ms, enumerate_ms - snapshot_ms,
                 descendants_total_ms, labels_total_ms, total_ms)
    return found


@dataclass(frozen=True)
class TeamsObservation:
    """Call evidence plus signs that a Teams sharing overlay obscures controls."""
    call: CallEvidence | None
    sharing_open: bool = False


def probe_teams_call() -> TeamsObservation:
    """Recognise calls from controls; recognise sharing UI only as continuity evidence."""
    found = inspect_teams_windows()
    sharing = False
    call = None
    for hwnd, title, process, controls in found:
        if is_call_controls(controls):
            call = CallEvidence(title, process, hwnd, controls[:40])
        # A sharing picker can hide the Leave button. It is never enough to
        # start a call; it can only keep an already-confirmed call open.
        if SHARE_WINDOW.search(title) or (
            any(SHARE_CONTROLS.search(label) for label in controls)
            and any(('screen' in label.lower() or 'window' in label.lower())
                    for label in controls)
        ):
            sharing = True
    return TeamsObservation(call=call, sharing_open=sharing)


def diagnose():
    """One-shot Teams accessibility check, for use during an active call."""
    if os.name != 'nt':
        print('Teams diagnostics require Windows.')
        return
    import pythoncom
    pythoncom.CoInitialize()
    try:
        found = inspect_teams_windows()
        if not found:
            print('No accessible desktop Teams windows found.')
        for hwnd, title, process, labels in found:
            print(f'\nWindow: {title!r} (process={process}, hwnd={hwnd})')
            print('Recognised active call:', is_call_controls(labels))
            print('Buttons:', ', '.join(labels[:80]) or '(none exposed)')
    finally:
        pythoncom.CoUninitialize()


class TeamsCallMonitor:
    """Polls Teams accessibility; confirms meeting-title transitions before splitting calls."""

    def __init__(self, on_event: Callable[[str, CallEvidence | None], None],
                 *, probe: Callable[[], TeamsObservation | CallEvidence | None] = probe_teams_call,
                 interval: float = 3, start_confirm: int = 2, end_confirm: int = 10,
                 transition_confirm: int = 2):
        self.on_event = on_event
        self.probe = probe
        self.interval = interval
        self.start_confirm = start_confirm
        self.end_confirm = end_confirm
        self.transition_confirm = max(1, transition_confirm)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active: CallEvidence | None = None
        self._present_count = 0
        self._absent_count = 0
        self._pending_title: str | None = None
        self._pending_count = 0
        self._pending_since: str | None = None

    def _clear_pending_transition(self) -> None:
        self._pending_title = None
        self._pending_count = 0
        self._pending_since = None

    def start(self):
        if os.name != 'nt':
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name='PunchCardTeamsMonitor')
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)

    def observe(self, observation: TeamsObservation | CallEvidence | None):
        """Keep calls continuous through UI changes; split confirmed meeting titles."""
        if isinstance(observation, TeamsObservation):
            evidence = observation.call
            sharing = observation.sharing_open
        else:
            evidence, sharing = observation, False

        if evidence:
            self._present_count += 1
            self._absent_count = 0
            if self._active is None:
                self._clear_pending_transition()
                if self._present_count >= self.start_confirm:
                    self._active = evidence
                    self.on_event('start', evidence)
                return

            old_title = self._active.title.casefold()
            new_title = evidence.title.casefold()
            if old_title != new_title:
                # The generic Teams window title often appears transiently when
                # sharing or Teams UI changes; it is not a new meeting identity.
                if new_title == 'teams call':
                    self._clear_pending_transition()
                    return
                if old_title == 'teams call':
                    # A previously unnamed call acquired its actual title.
                    self._active = evidence
                    self._clear_pending_transition()
                    self.on_event('update', evidence)
                    return

                if self._pending_title != new_title:
                    self._pending_title = new_title
                    self._pending_count = 1
                    # Timestamp the first observation, not the confirmation;
                    # otherwise a 3-second poll shifts the recorded boundary.
                    self._pending_since = datetime.now(timezone.utc).isoformat()
                else:
                    self._pending_count += 1

                if self._pending_count >= self.transition_confirm:
                    transition_at = self._pending_since
                    if PROFILE_TEAMS:
                        LOG.info('Teams call transition %r -> %r at %s',
                                 self._active.title, evidence.title, transition_at)
                    self._clear_pending_transition()
                    self._active = evidence
                    self.on_event('switch', replace(evidence, transition_at=transition_at))
                return

            self._clear_pending_transition()
            if evidence != self._active:
                self._active = evidence
                self.on_event('update', evidence)
            return

        self._present_count = 0
        self._clear_pending_transition()
        if sharing and self._active is not None:
            self._absent_count = 0
            return
        self._absent_count += 1
        if self._active is not None and self._absent_count >= self.end_confirm:
            self._active = None
            self._absent_count = 0
            self.on_event('end', None)

    def _run(self):
        # pywinauto's UIA backend requires COM initialisation on this thread.
        import pythoncom
        pythoncom.CoInitialize()
        try:
            while not self._stop.is_set():
                try:
                    started = time.perf_counter() if PROFILE_TEAMS else 0.0
                    cpu_started = time.thread_time() if PROFILE_TEAMS else 0.0
                    observation = self.probe()
                    if PROFILE_TEAMS:
                        probe_ms = (time.perf_counter() - started) * 1000
                        probe_cpu_ms = (time.thread_time() - cpu_started) * 1000
                        evidence = (observation.call if isinstance(observation, TeamsObservation)
                                    else observation)
                        sharing = (observation.sharing_open
                                   if isinstance(observation, TeamsObservation) else False)
                        LOG.info('Teams observation call=%r hwnd=%s sharing=%s '
                                 'probe=%.1fms thread_cpu=%.1fms active=%r absent_count=%s',
                                 evidence.title if evidence else None,
                                 evidence.window_handle if evidence else None,
                                 sharing, probe_ms, probe_cpu_ms,
                                 self._active.title if self._active else None,
                                 self._absent_count)
                    self.observe(observation)
                except Exception:
                    LOG.exception('Teams monitoring failed; retrying')
                    # Do not treat probing errors as evidence that a call ended.
                self._stop.wait(self.interval)
        finally:
            pythoncom.CoUninitialize()


if __name__ == '__main__':
    diagnose()
