import contextlib
import csv
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import export_users
import export_yandex360_users as multi
import messenger_members as mm


class MessengerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'users.csv'
        self.output = io.StringIO()
        self.redirect = contextlib.redirect_stdout(self.output)
        self.redirect.__enter__()
        self.addCleanup(self.redirect.__exit__, None, None, None)

    def csv(self, rows, fields=('email', 'default_email'), delimiter=';'):
        with self.path.open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, delimiter=delimiter)
            writer.writeheader()
            writer.writerows(rows)

    def test_csv_email_fallback_duplicates_and_custom_delimiter(self):
        self.csv([{'email': ' Alice@example.org '}, {'email': 'alice@EXAMPLE.ORG'},
                  {'default_email': 'bob@example.org'}], delimiter=',')
        users, duplicates = mm.read_logins(self.path, ',')
        self.assertEqual(users, [{'login': 'Alice@example.org'}, {'login': 'bob@example.org'}])
        self.assertEqual(duplicates, 1)

    def test_uid_or_nickname_is_not_a_login(self):
        self.csv([{'nickname': 'alice', 'id': '123'}], fields=('nickname', 'id'))
        with self.assertRaises(mm.MessengerError):
            mm.read_logins(self.path, ';')

    def test_invalid_email_aborts_entire_list(self):
        for email in ('', 'alice', 'a@@example.org', 'a b@example.org'):
            with self.subTest(email=email):
                self.csv([{'email': 'bob@example.org'}, {'email': email}])
                with self.assertRaises(mm.MessengerError):
                    mm.read_logins(self.path, ';')

    def test_subscribers_request_uses_bot_token_full_logins_and_post(self):
        with patch.object(mm.urllib.request, 'urlopen', return_value=io.BytesIO(b'{"ok":true}')) as call:
            mm.update_members('bot-test-token', 'test/chat', 'subscribers', [{'login': 'alice@example.org'}], 17)
        request = call.call_args.args[0]
        self.assertEqual(request.full_url, mm.API)
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(request.get_header('Authorization'), 'OAuth bot-test-token')
        self.assertEqual(json.loads(request.data), {
            'chat_id': 'test/chat', 'subscribers': [{'login': 'alice@example.org'}],
            'send_members_updated_notifications': False})
        self.assertEqual(call.call_args.kwargs['timeout'], 17)

    def test_large_list_split_at_500_and_order_preserved(self):
        users = [{'login': f'u{i}@example.org'} for i in range(1001)]
        with patch.object(mm, 'update_members') as call:
            mm.add_in_batches('bot-test-token', 'test/chat', 'members', users, 30)
        self.assertEqual([len(c.args[3]) for c in call.call_args_list], [500, 500, 1])
        self.assertEqual([u for c in call.call_args_list for u in c.args[3]], users)

    def test_http_200_ok_false_stops_after_confirmed_batch(self):
        users = [{'login': f'u{i}@example.org'} for i in range(1001)]
        responses = [io.BytesIO(b'{"ok":true}'), io.BytesIO(b'{"ok":false,"description":"Bot is not a member of the chat"}')]
        with patch.object(mm.urllib.request, 'urlopen', side_effect=responses) as call:
            with self.assertRaisesRegex(mm.MessengerError, '500/1001') as error:
                mm.add_in_batches('bot-test-token', 'test/chat', 'members', users, 30)
        self.assertIn('Bot is not a member', str(error.exception))
        self.assertEqual(call.call_count, 2)

    def test_http_error_redacts_token(self):
        error = urllib.error.HTTPError(mm.API, 403, 'Forbidden', {}, io.BytesIO(b'{"description":"bad bot-test-token"}'))
        with patch.object(mm.urllib.request, 'urlopen', side_effect=error):
            with self.assertRaises(mm.MessengerError) as caught:
                mm.update_members('bot-test-token', 'test/chat', 'members', [{'login': 'a@example.org'}], 30)
        self.assertNotIn('bot-test-token', str(caught.exception))
        self.assertIn('HTTP 403', str(caught.exception))

    def test_network_failure_does_not_retry_post(self):
        with patch.object(mm.urllib.request, 'urlopen', side_effect=urllib.error.URLError('offline')) as call:
            with self.assertRaisesRegex(mm.MessengerError, 'неизвестен'):
                mm.update_members('bot-test-token', 'test/chat', 'members', [{'login': 'a@example.org'}], 30)
        self.assertEqual(call.call_count, 1)

    def test_malformed_response_is_not_success(self):
        for body in (b'not-json', b'[]', b'{"ok":1}', b'{}'):
            with self.subTest(body=body), patch.object(mm.urllib.request, 'urlopen', return_value=io.BytesIO(body)):
                with self.assertRaises(mm.MessengerError):
                    mm.update_members('bot-test-token', 'test/chat', 'members', [{'login': 'a@example.org'}], 30)

    def test_no_terminal_skips_all_prompts_and_requests(self):
        with patch.object(mm.sys.stdin, 'isatty', return_value=False), patch('builtins.input') as prompt, patch.object(mm, 'add_in_batches') as send:
            mm.prompt_membership(self.path, ';', '')
        prompt.assert_not_called()
        send.assert_not_called()

    def test_empty_chat_id_or_cancel_do_not_send(self):
        self.csv([{'email': 'a@example.org'}])
        for answers in ([''], ['test/chat', ''], ['test/chat', 'members', 'нет']):
            with self.subTest(answers=answers), patch.object(mm.sys.stdin, 'isatty', return_value=True), patch('builtins.input', side_effect=answers), patch.object(mm, 'add_in_batches') as send:
                mm.prompt_membership(self.path, ';', 'bot-test-token')
                send.assert_not_called()

    def test_hidden_token_and_invalid_role_reprompt(self):
        self.csv([{'email': 'a@example.org'}])
        with patch.object(mm.sys.stdin, 'isatty', return_value=True), patch('builtins.input', side_effect=['test/chat', 'invalid', 'subscribers', 'ДА']), patch.object(mm.getpass, 'getpass', return_value='bot-test-token') as hidden, patch.object(mm, 'add_in_batches') as send:
            mm.prompt_membership(self.path, ';', '')
        hidden.assert_called_once()
        send.assert_called_once_with('bot-test-token', 'test/chat', 'subscribers', [{'login': 'a@example.org'}], 30)

    def test_empty_or_invalid_csv_never_sends(self):
        for rows in ([], [{'email': ''}]):
            self.csv(rows)
            with patch.object(mm.sys.stdin, 'isatty', return_value=True), patch('builtins.input', side_effect=['test/chat', 'members']), patch.object(mm, 'add_in_batches') as send:
                if rows:
                    with self.assertRaises(mm.MessengerError):
                        mm.prompt_membership(self.path, ';', 'bot-test-token')
                else:
                    mm.prompt_membership(self.path, ';', 'bot-test-token')
            send.assert_not_called()

    def test_eof_cancels(self):
        with patch.object(mm.sys.stdin, 'isatty', return_value=True), patch('builtins.input', side_effect=EOFError), patch.object(mm, 'add_in_batches') as send:
            mm.prompt_membership(self.path, ';', '')
        send.assert_not_called()

    def test_settings_do_not_mix_bot_and_directory_tokens(self):
        env = Path(self.temp.name) / '.env'
        env.write_text('OAUTH_TOKEN=directory-test-token\nORG_ID=123\nMESSENGER_BOT_TOKEN="bot-test-token" # comment\n', encoding='utf-8')
        with patch.dict(export_users.os.environ, {'MESSENGER_BOT_TOKEN': 'unrelated-token'}):
            self.assertEqual(export_users.credentials(env, 'dotenv'), ('directory-test-token', '123'))
            self.assertEqual(export_users.load_settings(env, 'dotenv')['MESSENGER_BOT_TOKEN'], 'bot-test-token')

    def test_main_exports_csv_before_prompt_and_export_only_skips_it(self):
        env = Path(self.temp.name) / '.env'
        env.write_text('OAUTH_TOKEN=directory-test-token\nORG_ID=123\nMESSENGER_BOT_TOKEN=bot-test-token\n', encoding='utf-8')
        argv = ['export_users.py', '--env-file', str(env), '--output', str(self.path)]
        def verify(path, delimiter, bot_token, timeout):
            self.assertTrue(path.is_file())
            self.assertEqual(mm.read_logins(path, delimiter)[0], [{'login': 'a@example.org'}])
            self.assertEqual(bot_token, 'bot-test-token')
        for only in (False, True):
            with patch.object(sys, 'argv', argv + (['--export-only'] if only else [])), patch.object(export_users, 'collect', return_value=[{'id': '1', 'email': 'a@example.org'}]), patch.object(export_users, 'prompt_membership', side_effect=verify) as prompt:
                self.assertEqual(export_users.main(), 0)
                self.assertEqual(prompt.call_count, int(not only))

    def test_main_keeps_csv_when_bot_api_fails(self):
        with patch.object(sys, 'argv', ['export_users.py', '--output', str(self.path)]), patch.object(export_users, 'credentials', return_value=('directory-test-token', '123')), patch.object(export_users, 'load_settings', return_value={}), patch.object(export_users, 'collect', return_value=[{'id': '1', 'email': 'a@example.org'}]), patch.object(export_users, 'prompt_membership', side_effect=mm.MessengerError('Bot API failed')):
            self.assertEqual(export_users.main(), 1)
        self.assertTrue(self.path.is_file())

    def test_legacy_passes_combined_csv_and_supports_export_only(self):
        base = Path(self.temp.name)
        (base / '.env').write_text('MESSENGER_BOT_TOKEN=bot-test-token\n', encoding='utf-8')
        for only in (False, True):
            with patch.object(sys, 'argv', ['export_yandex360_users.py'] + (['--export-only'] if only else [])), patch.object(multi, 'script_directory', return_value=base), patch.object(multi, 'read_configuration', return_value=[('123', 't1'), ('456', 't2')]), patch.object(multi, 'fetch_all_users', side_effect=[[{'email': 'a@example.org'}], [{'email': 'b@example.org'}]]), patch.object(multi.os, 'environ', {}), patch.object(multi, 'prompt_membership') as prompt:
                self.assertEqual(multi.main(), 0)
                self.assertEqual(prompt.call_count, int(not only))
                if not only:
                    path, delimiter, token, timeout = prompt.call_args.args
                    self.assertEqual(mm.read_logins(path, delimiter)[0], [{'login': 'a@example.org'}, {'login': 'b@example.org'}])
                    self.assertEqual(token, 'bot-test-token')


if __name__ == '__main__':
    unittest.main()
