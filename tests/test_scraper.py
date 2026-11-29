import contextlib
import csv
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

import linkedin_job_scraper as app


def job_card(job_id, title="Developer"):
    return (
        f'<li><h3 class="base-search-card__title">{title}</h3>'
        f'<h4>Example Co</h4><a class="base-card__full-link" '
        f'href="/jobs/view/{job_id}?tracking=example">View job</a></li>'
    )


class ScraperTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output_dir = Path(temporary.name)
        config_path = self.output_dir / 'config.json'
        config_path.write_text(json.dumps({
            'output_folder': str(self.output_dir),
            'save_to_downloads': False,
            'delay_between_requests': 0,
            'show_progress_bar': False,
            'log_to_file': False,
            'default_num_jobs': 12,
            'max_jobs_limit': 20,
        }), encoding='utf-8')
        self.config = app.Config(config_path)
        self.scraper = app.LinkedInJobScraper(self.config)
        self.addCleanup(self.scraper.network.session.close)

    def test_access_denial_and_rate_limits_stop_after_one_request(self):
        for status, error in ((403, app.AccessBlockedError), (429, app.RateLimitError)):
            with self.subTest(status=status):
                response = requests.Response()
                response.status_code = status
                response.headers['Retry-After'] = '120'
                with patch.object(self.scraper.network.session, 'get', return_value=response) as fetch:
                    with self.assertRaises(error) as raised:
                        self.scraper.scrape('Developer', 'India', 1)
                fetch.assert_called_once()
                if status == 429:
                    self.assertIn('120', str(raised.exception))

    def test_tls_errors_stop_without_retrying(self):
        error = requests.exceptions.SSLError('certificate verify failed')
        with patch.object(self.scraper.network.session, 'get', side_effect=error) as fetch:
            with self.assertRaises(app.SSLError):
                self.scraper.scrape('Developer', 'India', 1)
        fetch.assert_called_once()

    def test_unreachable_endpoint_retries_and_reports_connection_error(self):
        error = requests.exceptions.ConnectionError('unreachable endpoint')
        with patch.object(self.scraper.network.session, 'get', side_effect=error) as fetch:
            with patch.object(app.time, 'sleep'):
                with self.assertRaises(ConnectionError):
                    self.scraper.scrape('Developer', 'India', 1)
        self.assertEqual(fetch.call_count, self.config.get('max_retries'))

    def test_timeout_exhaustion_reports_connection_error(self):
        error = requests.exceptions.ConnectTimeout('timed out')
        with patch.object(self.scraper.network.session, 'get', side_effect=error) as fetch:
            with patch.object(app.time, 'sleep'):
                with self.assertRaisesRegex(ConnectionError, 'timed out'):
                    self.scraper.scrape('Developer', 'India', 1)
        self.assertEqual(fetch.call_count, self.config.get('max_retries'))

    def test_overlapping_pages_count_toward_unique_target(self):
        pages = [job_card(1) + job_card(2), job_card(2), job_card(3) + job_card(4)]
        with patch.object(self.scraper, 'fetch_job_page', side_effect=pages) as fetch:
            jobs = self.scraper.scrape('Developer', 'India', 3)
        self.assertEqual([call.args[2] for call in fetch.call_args_list], [0, 25, 50])
        self.assertEqual([job['url'].rsplit('/', 1)[-1] for job in jobs], ['1', '2', '3'])

    def test_duplicate_only_pages_stop_pagination(self):
        with patch.object(self.scraper, 'fetch_job_page', return_value=job_card(1)) as fetch:
            jobs = self.scraper.scrape('Developer', 'India', 2)
        self.assertEqual(fetch.call_count, 4)
        self.assertEqual(len(jobs), 1)

    def test_blank_job_count_uses_and_validates_configured_default(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with patch('builtins.input', side_effect=['Developer', '', '', '', '']):
                self.assertEqual(app.get_user_input(self.config)[2], 12)
            self.config.set('default_num_jobs', 30)
            with patch('builtins.input', side_effect=['Developer', '', '', '5', '', '']):
                self.assertEqual(app.get_user_input(self.config)[2], 5)

    def test_non_object_config_falls_back_to_defaults(self):
        self.config.config_path.write_text('[]', encoding='utf-8')
        with contextlib.redirect_stdout(io.StringIO()) as output:
            config = app.Config(self.config.config_path)
        self.assertIn('Expected a JSON object', output.getvalue())
        self.assertEqual(config.get('default_num_jobs'), 50)

    def test_unattended_mode_exports_without_prompting(self):
        response = requests.Response()
        response.status_code = 200
        response.encoding = 'utf-8'
        response._content = job_card(1, '+ Developer').encode()
        self.config.set('default_num_jobs', 1)
        with patch.object(app, 'Config', return_value=self.config):
            with patch.object(requests.Session, 'get', return_value=response) as fetch:
                with patch('builtins.input', side_effect=AssertionError('Unexpected prompt')):
                    with contextlib.redirect_stdout(io.StringIO()):
                        status = app.main(['--auto', '--title', 'Developer', '--experience', 'entry', '--json'])

        self.assertEqual(status, 0)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.kwargs['params']['f_E'], '2')
        with next(self.output_dir.glob('*.csv')).open(encoding='utf-8-sig', newline='') as exported:
            row, = csv.DictReader(exported)
        self.assertEqual(row['Job Title'], '[text] + Developer')
        self.assertEqual(row['Company'], 'Example Co')
        data = json.loads(next(self.output_dir.glob('linkedin_jobs_*.json')).read_text(encoding='utf-8'))
        self.assertEqual(data[0]['job_title'], '+ Developer')

    def test_unattended_job_count_respects_limit(self):
        stderr = io.StringIO()
        with patch.object(app, 'Config', return_value=self.config):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                status = app.main(['--auto', '--title', 'Developer', '--num-jobs', '21'])
        self.assertEqual(status, 2)
        self.assertIn('maximum limit of 20', stderr.getvalue())

    def test_failed_csv_export_reports_error_and_preserves_existing_file(self):
        self.scraper.jobs = self.scraper.parse_jobs(job_card(1))
        filename = self.output_dir / 'existing.csv'
        filename.write_text('previous results', encoding='utf-8')

        def fail_partway(frame, file, **kwargs):
            file.write('unfinished results')
            raise OSError('disk full')

        stderr = io.StringIO()
        with patch.object(app, 'Config', return_value=self.config):
            with patch.object(app, 'LinkedInJobScraper', return_value=self.scraper):
                with patch.object(self.scraper, 'scrape', return_value=self.scraper.jobs):
                    with patch.object(app.PathManager, 'generate_output_filename', return_value=filename.name):
                        with patch.object(app.pd.DataFrame, 'to_csv', autospec=True, side_effect=fail_partway):
                            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                                status = app.main(['--auto', '--title', 'Developer'])

        self.assertEqual(status, 1)
        self.assertIn('Could not save the CSV export', stderr.getvalue())
        self.assertEqual(filename.read_text(encoding='utf-8'), 'previous results')
        self.assertEqual(set(self.output_dir.iterdir()), {filename, self.config.config_path})


if __name__ == '__main__':
    unittest.main()
