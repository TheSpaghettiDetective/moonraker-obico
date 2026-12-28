import threading
import time
import unittest

from moonraker_obico import print_id_check
from moonraker_obico.print_id_check import PrintIdCheck, find_mismatches


OLD_JOB = {'job_id': '00002A', 'filename': 'part_3.gcode', 'status': 'completed', 'start_time': 1798238155.4, 'end_time': 1798238300.0, 'metadata': {'size': 1}}
RUNNING_JOB = {'job_id': '00002B', 'filename': 'part_4.gcode', 'status': 'in_progress', 'start_time': 1798239000.2, 'end_time': None}
PRINTING_PART_4 = {'filename': 'part_4.gcode', 'state': 'printing', 'print_duration': 0.0, 'total_duration': 0.4, 'info': {'total_layer': 3}}


class FakeMoonraker:
    def __init__(self, jobs, fail=False):
        self.jobs = jobs
        self.fail = fail
        self.calls = []

    def api_get(self, method, **kwargs):
        self.calls.append((method, kwargs))
        if self.fail:
            raise RuntimeError('moonraker is down')
        if method == 'server/history/list':
            return {'count': len(self.jobs), 'jobs': self.jobs}
        if method == 'server/info':
            return {'moonraker_version': 'v0.8.0', 'klippy_state': 'ready', 'websocket_count': 3, 'components': ['history']}
        raise AssertionError(method)


class FakeSentry:
    def __init__(self):
        self.messages = []
        self.sent = threading.Event()

    def captureMessage(self, *args, **kwargs):
        self.messages.append((args, kwargs))
        self.sent.set()


class FindMismatchesTests(unittest.TestCase):

    def test_running_job_with_the_same_file_is_the_current_print(self):
        self.assertEqual(find_mismatches(RUNNING_JOB, PRINTING_PART_4), [])

    def test_finished_job_of_another_file(self):
        self.assertEqual(find_mismatches(OLD_JOB, PRINTING_PART_4), ['job_not_in_progress', 'filename_differs'])

    def test_finished_job_of_the_same_file(self):
        # The same file printed twice in a row: only the job's status tells the two prints apart.
        job = dict(OLD_JOB, filename='part_4.gcode')
        self.assertEqual(find_mismatches(job, PRINTING_PART_4), ['job_not_in_progress'])

    def test_no_job(self):
        self.assertEqual(find_mismatches(None, PRINTING_PART_4), ['no_job_in_history'])


class SentryEventTests(unittest.TestCase):

    def test_nothing_is_cut_from_the_event_by_sentrys_size_limits(self):
        import sentry_sdk
        events = []
        sentry_sdk.init(dsn='https://k@localhost.invalid/1', default_integrations=False, before_send=lambda e, h: events.append(e))
        self.addCleanup(sentry_sdk.init)

        class RealSentry:
            def captureMessage(self, *args, **kwargs):
                sentry_sdk.capture_message(*args, **kwargs)

        full_job = dict(OLD_JOB, print_duration=1.0, total_duration=2.0, exists=True)
        PrintIdCheck(FakeMoonraker([full_job] * 3), RealSentry(), second_look_delay_seconds=0.05).check(
            full_job, dict(PRINTING_PART_4, message=''), 'print_started', previous_print_ts=1798238155)
        deadline = time.time() + 2
        while not events and time.time() < deadline:
            time.sleep(0.02)

        extra = events[0]['extra']
        self.assertEqual(len(extra['when_print_id_was_taken']), 8)
        self.assertEqual(len(extra['when_print_id_was_taken']['latest_job']), len(print_id_check.JOB_FIELDS))
        self.assertEqual(len(extra['after_delay']['history']), 3)
        self.assertEqual(extra['after_delay']['history'][2]['job_id'], '00002A')
        self.assertEqual(extra['after_delay']['server_info']['moonraker_version'], 'v0.8.0')
        self.assertEqual(events[0]['tags']['moonraker_version'], 'v0.8.0')


class PrintIdCheckTests(unittest.TestCase):

    def check(self, job, jobs_later, fail=False, **kwargs):
        moonraker = FakeMoonraker(jobs_later, fail=fail)
        sentry = FakeSentry()
        checker = PrintIdCheck(moonraker, sentry, second_look_delay_seconds=0.05)
        result = checker.check(job, PRINTING_PART_4, 'print_started', **kwargs)
        return checker, moonraker, sentry, result

    def test_nothing_is_sent_for_the_current_print(self):
        _, moonraker, sentry, result = self.check(RUNNING_JOB, [RUNNING_JOB])
        time.sleep(0.2)
        self.assertEqual(result, [])
        self.assertEqual(sentry.messages, [])
        self.assertEqual(moonraker.calls, [])

    def test_old_job_is_reported_with_what_moonraker_has_a_moment_later(self):
        _, _, sentry, result = self.check(OLD_JOB, [OLD_JOB], previous_print_ts=1798238155)
        self.assertEqual(result, ['job_not_in_progress', 'filename_differs'])
        self.assertTrue(sentry.sent.wait(2))
        (args, kwargs) = sentry.messages[0]
        self.assertEqual(args, (print_id_check.SENTRY_MESSAGE,))
        taken, later = kwargs['extras']['when_print_id_was_taken'], kwargs['extras']['after_delay']
        self.assertEqual(taken['latest_job']['job_id'], '00002A')
        self.assertEqual(taken['latest_job']['status'], 'completed')
        self.assertNotIn('metadata', taken['latest_job'])
        self.assertEqual(taken['print_stats']['filename'], 'part_4.gcode')
        self.assertNotIn('info', taken['print_stats'])
        self.assertTrue(taken['job_is_previous_print'])
        self.assertEqual(later['mismatches'], ['job_not_in_progress', 'filename_differs'])
        self.assertEqual(later['server_info'], {'moonraker_version': 'v0.8.0', 'klippy_state': 'ready', 'websocket_count': 3})
        self.assertEqual(kwargs['tags']['moonraker_version'], 'v0.8.0')
        self.assertEqual(kwargs['tags']['recorded_late'], 'false')
        self.assertEqual(kwargs['tags']['print_id_mismatch'], 'job_not_in_progress,filename_differs')

    def test_job_recorded_late_is_marked(self):
        _, _, sentry, _ = self.check(OLD_JOB, [RUNNING_JOB, OLD_JOB])
        self.assertTrue(sentry.sent.wait(2))
        kwargs = sentry.messages[0][1]
        self.assertEqual(kwargs['extras']['after_delay']['mismatches'], [])
        self.assertEqual(kwargs['tags']['recorded_late'], 'true')

    def test_same_print_is_reported_once(self):
        checker, _, sentry, _ = self.check(None, [])
        for _ in range(20):
            checker.check(None, PRINTING_PART_4, 'print_id_unknown')
        time.sleep(0.3)
        self.assertEqual(len(sentry.messages), 1)
        self.assertEqual(sentry.messages[0][1]['extras']['when_print_id_was_taken']['mismatches'], ['no_job_in_history'])

    def test_reports_are_capped_per_run(self):
        checker, _, sentry, _ = self.check(OLD_JOB, [OLD_JOB])
        for i in range(20):
            checker.check(dict(OLD_JOB, job_id=str(i)), PRINTING_PART_4, 'print_started')
        time.sleep(0.4)
        self.assertEqual(len(sentry.messages), print_id_check.MAX_REPORTS_PER_RUN)

    def test_report_is_still_sent_when_moonraker_cannot_be_asked_again(self):
        _, _, sentry, _ = self.check(OLD_JOB, [], fail=True)
        self.assertTrue(sentry.sent.wait(2))
        later = sentry.messages[0][1]['extras']['after_delay']
        self.assertEqual(later['history'], 'failed: RuntimeError')
        self.assertEqual(later['server_info'], 'failed: RuntimeError')

    def test_bad_input_never_raises(self):
        checker = PrintIdCheck(FakeMoonraker([]), FakeSentry(), second_look_delay_seconds=0.05)
        self.assertEqual(checker.check('not a job', PRINTING_PART_4, 'print_started'), [])
        self.assertEqual(checker.check({'start_time': 'abc', 'status': 'completed'}, None, 'print_started'), [])


if __name__ == '__main__':
    unittest.main()
