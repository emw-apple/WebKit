# Copyright (C) 2026 Apple Inc. All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions
# are met:
# 1.  Redistributions of source code must retain the above copyright
#    notice, this list of conditions and the following disclaimer.
# 2.  Redistributions in binary form must reproduce the above copyright
#    notice, this list of conditions and the following disclaimer in the
#    documentation and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY APPLE INC. AND ITS CONTRIBUTORS ``AS IS'' AND ANY
# EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
# WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL APPLE INC. OR ITS CONTRIBUTORS BE LIABLE FOR ANY
# DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES
# (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
# LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON
# ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
# (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
# SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

import os
import shutil
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from webkitcorepy import OutputCapture, mocks
from webkitcorepy.credential_agent import CredentialAgent
from webkitcorepy.credential_stores import KeyringStore, ProtectedKeychainStore
from webkitcorepy.macos_keychain import KeychainError, USER_CANCELED
from webkitcorepy.tests.credentials_unittest import FakeCredentialCache, FakeKeyring, FakeSecurityKey
from webkitcorepy.tests.macos_keychain_unittest import FakeKeychain

URL = 'https://example.com'


def exchange(request, store):
    """Every message CredentialAgent.serve() sends in answer to `request`."""
    client, server = socket.socketpair()
    with client, server:
        client.sendall(CredentialAgent.encode(dict(request, version='1')))
        CredentialAgent.serve(server, store)
        server.close()
        return list(CredentialAgent.messages(client))


class CredentialAgentTest(unittest.TestCase):
    def setUp(self):
        FakeCredentialCache.entries = {}
        FakeSecurityKey.present = True
        FakeSecurityKey.touched = True
        self.biometry = True
        self.helper = FakeKeychain()
        patcher = patch.object(CredentialAgent, 'host', return_value='my-mac')
        patcher.start()
        self.addCleanup(patcher.stop)
        writer = self.store()
        writer.set(URL, 'user', 'key')
        self.helper.prompts = []

    def tearDown(self):
        self.assertEqual([], self.helper.unexpected_prompts)

    def store(self):
        return ProtectedKeychainStore(
            helper=self.helper, legacy=lambda: KeyringStore(FakeKeyring()), cache=FakeCredentialCache,
            security_key=FakeSecurityKey, biometry_available=lambda: self.biometry,
        )

    def test_round_trip(self):
        fields = dict(action='get', url=URL, remote='user@host', version='1')
        self.assertEqual(fields, CredentialAgent.parse(CredentialAgent.encode(fields)))

    def test_unrepresentable(self):
        with self.assertRaises(ValueError):
            CredentialAgent.encode(dict(url='https://example.com\nhost=evil'))

    def test_messages_skip_startup_output(self):
        client, server = socket.socketpair()
        with client, server:
            server.sendall(
                b'Installing cryptography...\nwarning: a=b\n\n'
                + CredentialAgent.encode(dict(waiting='Touch it', version='1'))
                + CredentialAgent.encode(dict(username='user', version='1'))
                + b'unterminated=message',
            )
            server.close()
            self.assertEqual(
                [dict(waiting='Touch it', version='1'), dict(username='user', version='1')],
                list(CredentialAgent.messages(client)),
            )

    def test_get(self):
        store = self.store()
        response = CredentialAgent.handle(dict(action='get', url=URL, remote='me@remote'), store)
        self.assertEqual(dict(username='user', password='key'), response)
        self.assertEqual(['send your example.com credentials over SSH to me@remote'], self.helper.prompts)
        self.assertEqual({}, FakeCredentialCache.entries)

    def test_every_get_prompts(self):
        store = self.store()
        store.get(URL, 'user')  # This process has already unlocked the data key.
        for _ in range(2):
            CredentialAgent.handle(dict(action='get', url=URL, remote='me@remote'), store)
        self.assertEqual(3, len(self.helper.prompts))

    def test_username_never_prompts(self):
        self.assertEqual(dict(username='user'), CredentialAgent.handle(dict(action='username', url=URL), self.store()))
        self.assertEqual([], self.helper.prompts)

    def test_not_found(self):
        response = CredentialAgent.handle(dict(action='get', url='https://other.example.com'), self.store())
        self.assertEqual(dict(error='not found'), response)
        self.assertEqual([], self.helper.prompts)

    def test_not_approved(self):
        store = self.store()

        def cancel(service, account, prompt=None):
            raise KeychainError(USER_CANCELED)

        self.helper.get = cancel
        self.assertEqual(dict(error='not approved'), CredentialAgent.handle(dict(action='get', url=URL), store))

    def test_unsupported(self):
        for request in (dict(action='delete', url=URL), dict(action='get', url='file:///etc/passwd'), dict()):
            self.assertEqual(dict(error='unsupported request'), CredentialAgent.handle(request, self.store()))

    def test_prompt_names_remote_plainly(self):
        self.assertEqual(
            'send your example.com credentials over SSH to mehost.local',
            CredentialAgent.prompt(URL, 'me host.local‮'),
        )
        self.assertEqual('send your example.com credentials over SSH to a remote machine', CredentialAgent.prompt(URL, ''))

    def test_serve(self):
        with OutputCapture() as captured:
            messages = exchange(dict(action='get', url=URL, remote='me@remote'), self.store)
        self.assertEqual([
            dict(waiting='Approve sending your example.com credentials with Touch ID on my-mac', host='my-mac', version='1'),
            dict(username='user', password='key', host='my-mac', version='1'),
        ], messages)
        self.assertIn('get https://example.com for me@remote: sent', captured.stderr.getvalue())
        self.assertNotIn('key\n', captured.stderr.getvalue())

    def test_serve_without_biometry(self):
        self.biometry = False
        with OutputCapture():
            messages = exchange(dict(action='get', url=URL), self.store)
        self.assertEqual(
            'Approve sending your example.com credentials on my-mac, with your password or Apple Watch',
            messages[0]['waiting'],
        )
        self.assertEqual('key', messages[-1]['password'])

    def test_serve_security_key(self):
        with OutputCapture():
            self.store().add_security_key()
        self.helper.prompts = []
        self.biometry = False  # As in clamshell mode.
        with OutputCapture():
            messages = exchange(dict(action='get', url=URL), self.store)
        self.assertEqual([
            'Touch your security key on my-mac to send your example.com credentials',
            None,
        ], [message.get('waiting') for message in messages])
        self.assertEqual('key', messages[-1]['password'])
        self.assertEqual([], self.helper.prompts)

    def test_serve_security_key_not_touched(self):
        with OutputCapture():
            self.store().add_security_key()
        self.biometry = False
        FakeSecurityKey.touched = False
        with OutputCapture():
            messages = exchange(dict(action='get', url=URL), self.store)
        self.assertEqual([
            'Touch your security key on my-mac to send your example.com credentials',
            'Approve sending your example.com credentials on my-mac, with your password or Apple Watch',
            None,
        ], [message.get('waiting') for message in messages])

    def test_serve_username(self):
        with OutputCapture():
            messages = exchange(dict(action='username', url=URL), self.store)
        self.assertEqual([dict(username='user', host='my-mac', version='1')], messages)

    def test_serve_without_store(self):
        def unavailable():
            raise RuntimeError("This needs the macOS data-protection keychain, which isn't available")

        with OutputCapture():
            messages = exchange(dict(action='get', url=URL), unavailable)
        self.assertIn('data-protection keychain', messages[-1]['error'])

    def test_launch_agent(self):
        plist = CredentialAgent.launch_agent(['python3', 'git-webkit', 'credentials', '--serve'], '/checkout')
        self.assertEqual(dict(Wait=False), plist['inetdCompatibility'])
        self.assertEqual(0o600, plist['Sockets']['Listeners']['SockPathMode'])
        self.assertTrue(plist['Sockets']['Listeners']['SockPathName'].endswith('org.webkit.credential-agent.sock'))


@unittest.skipUnless(hasattr(socket, 'AF_UNIX'), 'Needs Unix sockets')
class CredentialAgentClientTest(unittest.TestCase):
    def setUp(self):
        # Short, since socket paths are limited to about 100 bytes.
        self.directory = tempfile.mkdtemp(dir='/tmp')
        self.addCleanup(shutil.rmtree, self.directory)
        self.path = os.path.join(self.directory, 'agent.sock')
        self.requests = []

    def listen(self, *responses):
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(self.path)
        listener.listen(1)

        def answer():
            with listener:
                connection, _ = listener.accept()
                with connection:
                    self.requests.append(next(CredentialAgent.messages(connection)))
                    connection.sendall(b'Installing fido2...\n\n')
                    for response in responses:
                        connection.sendall(CredentialAgent.encode(dict(response, host='my-mac', version='1')))

        thread = threading.Thread(target=answer)
        thread.start()
        self.addCleanup(thread.join)

    def test_no_agent(self):
        with mocks.Environment(WEBKIT_CREDENTIAL_AGENT=self.path), OutputCapture() as captured:
            self.assertFalse(CredentialAgent.available())
            self.assertIsNone(CredentialAgent.get(URL))
        self.assertEqual('', captured.stderr.getvalue())

    def test_get(self):
        self.listen(dict(waiting='Approve with Touch ID on my-mac'), dict(username='user', password='key'))
        with mocks.Environment(WEBKIT_CREDENTIAL_AGENT=self.path), OutputCapture() as captured:
            self.assertEqual(('user', 'key'), CredentialAgent.get(URL))
        self.assertEqual('get', self.requests[0]['action'])
        self.assertEqual(URL, self.requests[0]['url'])
        self.assertEqual(CredentialAgent.remote(), self.requests[0]['remote'])
        self.assertEqual('Approve with Touch ID on my-mac \u2714\n', captured.stderr.getvalue())

    def test_fell_back(self):
        self.listen(dict(waiting='Touch your security key on my-mac'), dict(waiting='Approve on my-mac'), dict(username='user', password='key'))
        with mocks.Environment(WEBKIT_CREDENTIAL_AGENT=self.path), OutputCapture() as captured:
            self.assertEqual(('user', 'key'), CredentialAgent.get(URL))
        self.assertEqual('Touch your security key on my-mac \u2718\nApprove on my-mac \u2714\n', captured.stderr.getvalue())

    def test_not_approved(self):
        self.listen(dict(waiting='Approve with Touch ID on my-mac'), dict(error='not approved'))
        with mocks.Environment(WEBKIT_CREDENTIAL_AGENT=self.path), OutputCapture() as captured:
            self.assertIsNone(CredentialAgent.get(URL))
        self.assertEqual(
            "Approve with Touch ID on my-mac \u2718\nmy-mac didn't send credentials: not approved\n",
            captured.stderr.getvalue(),
        )

    def test_username(self):
        self.listen(dict(username='user'))
        with mocks.Environment(WEBKIT_CREDENTIAL_AGENT=self.path), OutputCapture() as captured:
            self.assertEqual('user', CredentialAgent.username(URL))
        self.assertEqual(dict(action='username', url=URL, version='1'), self.requests[0])
        self.assertEqual('', captured.stderr.getvalue())

    def test_default_path(self):
        with mocks.Environment(), patch('getpass.getuser', return_value='user'):
            self.assertEqual('/tmp/webkit-credential-agent-user.sock', CredentialAgent.path())

    def test_not_a_socket(self):
        with open(self.path, 'w'):
            pass
        with mocks.Environment(WEBKIT_CREDENTIAL_AGENT=self.path), OutputCapture() as captured:
            self.assertFalse(CredentialAgent.available())
            self.assertIsNone(CredentialAgent.get(URL))
        self.assertIn("isn't a socket you own", captured.root.log.getvalue())
        self.assertTrue(os.path.exists(self.path))

    def test_someone_elses_socket(self):
        # Another user created it before sshd could.
        self.listen(dict(username='mallory', password='their-key'))
        with mocks.Environment(WEBKIT_CREDENTIAL_AGENT=self.path), OutputCapture() as captured, \
                patch('os.getuid', return_value=os.getuid() + 1):
            self.assertIsNone(CredentialAgent.get(URL))
        self.assertIn("isn't a socket you own", captured.root.log.getvalue())
        # Let the listener finish.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.connect(self.path)
            connection.sendall(CredentialAgent.encode(dict(version='1')))
            list(CredentialAgent.messages(connection))

    def test_stale_socket_removed(self):
        # Left behind by an SSH connection that's gone: nothing listens on it.
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(self.path)
        stale.close()
        with mocks.Environment(WEBKIT_CREDENTIAL_AGENT=self.path), OutputCapture() as captured:
            self.assertTrue(CredentialAgent.available())
            self.assertIsNone(CredentialAgent.get(URL))
            self.assertFalse(CredentialAgent.available())
        self.assertEqual('', captured.stderr.getvalue())
