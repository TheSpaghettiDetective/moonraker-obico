"""Reports the cases where the print ID sent to the Obico server is not the ID of the current print.

The print ID is the start time of the latest job in Moonraker's job history. When Moonraker did not
record the print that is now running, the latest job is an older print, and the server receives the
new print under the older print's ID (the server's "Ended print is re-surrected!" error).

This module changes nothing about which ID is sent. It only notices that the latest job does not
look like the current print, and sends one Sentry report with what is needed to find out why.
"""

import logging
import threading
import time

from .redaction import redact_sensitive_data
from .utils import run_in_thread

_logger = logging.getLogger('obico.print_id_check')

SENTRY_MESSAGE = 'Print ID is not from the current print'

NO_JOB_IN_HISTORY = 'no_job_in_history'
JOB_NOT_IN_PROGRESS = 'job_not_in_progress'
FILENAME_DIFFERS = 'filename_differs'

# Moonraker records a job a moment after Klipper reports the print. Look at the history again after
# this long, so that the report shows whether the job was recorded late or not at all.
SECOND_LOOK_DELAY_SECONDS = 5

# A printer that keeps hitting this would otherwise send one report per print, or per status update
# when there is no job at all.
MAX_REPORTS_PER_RUN = 5

JOB_FIELDS = ('job_id', 'filename', 'status', 'start_time', 'end_time', 'print_duration', 'total_duration', 'exists')
PRINT_STATS_FIELDS = ('filename', 'state', 'print_duration', 'total_duration', 'message')
SERVER_INFO_FIELDS = ('moonraker_version', 'api_version_string', 'klippy_state', 'klippy_connected', 'websocket_count')


def find_mismatches(job, print_stats):
    """How the latest job in Moonraker's history differs from the print Klipper says is running.

    An empty list means the job looks like the current print.
    """
    if not job:
        return [NO_JOB_IN_HISTORY]

    mismatches = []
    if job.get('status') != 'in_progress':
        mismatches.append(JOB_NOT_IN_PROGRESS)
    if job.get('filename') != (print_stats or {}).get('filename'):
        mismatches.append(FILENAME_DIFFERS)
    return mismatches


def _only(fields, data):
    return {k: data.get(k) for k in fields if k in data} if isinstance(data, dict) else data


class PrintIdCheck:

    def __init__(self, moonrakerconn, sentry, second_look_delay_seconds=SECOND_LOOK_DELAY_SECONDS):
        self.moonrakerconn = moonrakerconn
        self.sentry = sentry
        self.second_look_delay_seconds = second_look_delay_seconds
        self._lock = threading.Lock()
        self._reported = set()

    def check(self, job, print_stats, trigger, previous_print_ts=None):
        """Call right after the latest job was fetched to become the print ID.

        trigger: why the plugin looked for the print ID ('print_started', or 'print_id_unknown' when
        the plugin found a print already running).
        previous_print_ts: the ID of the last print this plugin run sent to the server, if any.

        Returns the list of mismatches. Never raises.
        """
        try:
            print_stats = print_stats or {}
            mismatches = find_mismatches(job, print_stats)
            if not mismatches:
                return mismatches

            key = ((job or {}).get('job_id'), print_stats.get('filename'))
            with self._lock:
                if key in self._reported or len(self._reported) >= MAX_REPORTS_PER_RUN:
                    return mismatches
                self._reported.add(key)

            start_time = (job or {}).get('start_time')
            context = {
                'mismatches': mismatches,
                'trigger': trigger,
                'latest_job': _only(JOB_FIELDS, job),
                'print_stats': _only(PRINT_STATS_FIELDS, print_stats),
                'previous_print_ts': previous_print_ts,
                'job_is_previous_print': bool(start_time is not None and previous_print_ts is not None and int(start_time) == previous_print_ts),
                'seconds_since_job_start': round(time.time() - start_time, 1) if start_time is not None else None,
                'checked_at': time.time(),
            }
            _logger.warning('{}: {}'.format(SENTRY_MESSAGE, redact_sensitive_data(context)))
            run_in_thread(self._second_look_and_report, context)
            return mismatches
        except Exception:
            _logger.exception('print ID check failed')
            return []

    def _second_look_and_report(self, context):
        try:
            time.sleep(self.second_look_delay_seconds)
            later = {}

            try:
                history = self.moonrakerconn.api_get('server/history/list', raise_for_status=True, order='desc', limit=3)
                jobs = [_only(JOB_FIELDS, j) for j in (history or {}).get('jobs', [])]
                later['history'] = jobs
                first_job = jobs[0] if jobs else None
                later['mismatches'] = find_mismatches(first_job, context['print_stats'])
            except Exception as e:
                later['history'] = 'failed: {}'.format(type(e).__name__)

            moonraker_version = None
            try:
                server_info = self.moonrakerconn.api_get('server/info', raise_for_status=True) or {}
                later['server_info'] = _only(SERVER_INFO_FIELDS, server_info)
                moonraker_version = server_info.get('moonraker_version')
            except Exception as e:
                later['server_info'] = 'failed: {}'.format(type(e).__name__)

            # Sentry keeps at most 10 keys of a dict, so the report is two small dicts and not one large one.
            extras = redact_sensitive_data({'when_print_id_was_taken': context, 'after_delay': later})
            _logger.warning('{}, {}s later: {}'.format(SENTRY_MESSAGE, self.second_look_delay_seconds, extras['after_delay']))
            self.sentry.captureMessage(
                SENTRY_MESSAGE,
                level='warning',
                extras=extras,
                tags={
                    'print_id_mismatch': ','.join(context['mismatches']),
                    'print_id_trigger': context['trigger'],
                    'recorded_late': str(later.get('mismatches') == []).lower(),
                    'moonraker_version': moonraker_version or 'unknown',
                },
            )
        except Exception:
            _logger.exception('print ID report failed')
