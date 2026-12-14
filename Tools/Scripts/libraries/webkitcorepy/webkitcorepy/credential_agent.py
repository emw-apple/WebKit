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

"""Lends credentials from the Mac the user is sitting at to the machines they SSH into.

Over SSH, Touch ID and security keys can't unlock the remote machine's credentials: Touch ID needs that
machine's GUI session, and a security key needs a touch where it's plugged in. Instead, the user's own Mac
listens on a Unix socket (`git webkit credentials --install-agent` has launchd start `--serve` for each
connection), and SSH forwards it to the remote machine, at a path named after the remote user (ssh's %r):

    Host build-machine
        RemoteForward /tmp/webkit-credential-agent-%r.sock %d/Library/Caches/org.webkit.credential-agent.sock

Every key the agent sends needs a fresh unlock on the user's Mac, naming the remote machine. While the
connection lasts, anything on the remote machine that can use the socket (processes running as the user,
and root) can ask, but only the user can approve. The remote machine keeps what it receives in git's
credential-cache, like the keys it unlocks itself.
"""

from __future__ import annotations

import getpass
import logging
import os
import plistlib
import re
import socket
import stat
import subprocess
import sys
import time
from typing import Callable, Iterator
from urllib.parse import urlparse

from webkitcorepy.credential_stores import ProtectedKeychainStore
from webkitcorepy.environment import Environment
from webkitcorepy.macos_keychain import KeychainError
from webkitcorepy.security_key import SecurityKeyError
from webkitcorepy.terminal import Terminal

log = logging.getLogger(__name__)


class CredentialAgent(object):
    LABEL = 'org.webkit.credential-agent'
    # Where SSH forwards the agent on remote machines, which ssh can name without knowing the remote home
    # directory. WEBKIT_CREDENTIAL_AGENT overrides it.
    REMOTE_SOCKET = '/tmp/webkit-credential-agent-{user}.sock'
    # Where launchd listens on the user's Mac. It's a different path, so that the Mac's own tools
    # don't mistake it for an agent forwarded from elsewhere.
    LOCAL_SOCKET = '~/Library/Caches/{}.sock'.format(LABEL)
    LAUNCH_AGENT = '~/Library/LaunchAgents/{}.plist'.format(LABEL)
    LOG = '~/Library/Logs/{}.log'.format(LABEL)

    # Long enough for the user to notice the dialog on their Mac.
    TIMEOUT = 120
    VERSION = '1'
    MAX_MESSAGE = 64 * 1024

    @classmethod
    def path(cls) -> str:
        return os.path.expanduser(Environment.instance().get('WEBKIT_CREDENTIAL_AGENT') or cls.REMOTE_SOCKET.format(user=getpass.getuser()))

    @classmethod
    def available(cls) -> bool:
        """Whether an SSH connection may have forwarded the agent here. The socket can outlive the connection."""
        if not hasattr(socket, 'AF_UNIX') or not hasattr(os, 'getuid'):
            return False
        path = cls.path()
        try:
            status = os.lstat(path)
        except OSError:
            return False
        # Anyone can create the path in /tmp before sshd does. Whatever listened there could answer with its
        # own credentials, so only a socket that's the user's own can be the agent.
        if not stat.S_ISSOCK(status.st_mode) or status.st_uid != os.getuid():
            log.warning("Ignoring '{}', which isn't a socket you own".format(path))
            return False
        return True

    @classmethod
    def encode(cls, fields: dict[str, str]) -> bytes:
        if any('\n' in value or '\0' in value or '\n' in key or '=' in key for key, value in fields.items()):
            raise ValueError("The credential agent's protocol can't represent newlines or NUL characters")
        return (''.join('{}={}\n'.format(key, value) for key, value in fields.items()) + '\n').encode('utf-8')

    @classmethod
    def parse(cls, block: bytes) -> dict[str, str]:
        return dict(line.split('=', 1) for line in block.decode('utf-8', errors='replace').splitlines() if '=' in line)

    @classmethod
    def messages(cls, connection: socket.socket) -> Iterator[dict[str, str]]:
        """Each message from the other end, until it closes the connection. Under launchd, the server's output
        goes to the connection until it redirects it, so this skips whatever it printed while starting, like
        AutoInstall's progress, which has no version."""
        data = b''
        while True:
            while b'\n\n' in data:
                block, data = data.split(b'\n\n', 1)
                message = cls.parse(block)
                if message.get('version'):
                    yield message
            if len(data) > cls.MAX_MESSAGE:
                return
            chunk = connection.recv(4096)
            if not chunk:
                return
            data += chunk

    @classmethod
    def request(cls, waiting: Callable[[dict[str, str]], None] | None = None, **fields: str) -> dict[str, str]:
        """The agent's response, or nothing if no agent is listening. Before responding, the agent may say
        what it's waiting for the user to do, in messages passed to `waiting`."""
        if not cls.available():
            return {}
        path = cls.path()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            # Applies to each message, so the agent can wait longer for the user by saying what it's waiting for.
            connection.settimeout(cls.TIMEOUT)
            try:
                connection.connect(path)
            except ConnectionRefusedError:
                # Left behind by an SSH connection that's gone. Unless sshd has StreamLocalBindUnlink set,
                # it can't forward the agent here again until the socket is removed.
                try:
                    os.unlink(path)
                except OSError:
                    pass
                return {}
            except OSError:
                return {}
            try:
                connection.sendall(cls.encode(dict(fields, version=cls.VERSION)))
                for message in cls.messages(connection):
                    if 'waiting' not in message:
                        return message
                    if waiting:
                        waiting(message)
                return {}
            except socket.timeout:
                return dict(error='timed out')
            except OSError as error:
                return dict(error=str(error))

    @classmethod
    def remote(cls) -> str:
        return '{}@{}'.format(getpass.getuser(), socket.gethostname())

    @classmethod
    def username(cls, url: str) -> str | None:
        """The username the agent has for `url`. Never prompts."""
        return cls.request(action='username', url=url).get('username') or None

    @classmethod
    def get(cls, url: str) -> tuple[str, str] | None:
        spinners: list[Terminal.Spinner] = []

        def waiting(message: dict[str, str]) -> None:
            # A new message means the last way of asking is over, as when no security key was touched in time.
            if spinners:
                spinners[-1].stop(succeeded=False)
            spinners.append(Terminal.Spinner(message['waiting']))
            spinners[-1].start()

        response: dict[str, str] = {}
        try:
            response = cls.request(waiting, action='get', url=url, remote=cls.remote())
        finally:
            if spinners:
                spinners[-1].stop(succeeded=bool(response.get('password')))
        if response.get('username') and response.get('password'):
            return response['username'], response['password']
        if response.get('error') and response['error'] != 'not found':
            sys.stderr.write("{} didn't send credentials: {}\n".format(response.get('host') or 'The Mac you connected from', response['error']))
        return None

    @classmethod
    def prompt(cls, url: str, remote: str) -> str:
        # The remote machine names itself, so keep what it can put in the dialog short and plain.
        remote = re.sub(r'[^A-Za-z0-9@._-]', '', remote)[:64] or 'a remote machine'
        return 'send your {} credentials over SSH to {}'.format(urlparse(url).netloc, remote)

    @classmethod
    def host(cls) -> str:
        return socket.gethostname()

    @classmethod
    def waiting(cls, url: str, method: str) -> str:
        """What the remote machine shows while this Mac waits for the user to unlock their credentials `method`."""
        template = {
            ProtectedKeychainStore.SECURITY_KEY: 'Touch your security key on {host} to send your {service} credentials',
            ProtectedKeychainStore.BIOMETRY: 'Approve sending your {service} credentials with Touch ID on {host}',
        }.get(method, 'Approve sending your {service} credentials on {host}, with your password or Apple Watch')
        return template.format(host=cls.host(), service=urlparse(url).netloc)

    @classmethod
    def handle(
        cls, request: dict[str, str], store: ProtectedKeychainStore, waiting: Callable[[str], None] = lambda message: None,
    ) -> dict[str, str]:
        url = request.get('url', '')
        action = request.get('action')
        if not url.startswith(('https://', 'http://')) or action not in ('get', 'username'):
            return dict(error='unsupported request')
        username = store.username(url, authenticate=False)
        if not username:
            return dict(error='not found')
        if action == 'username':
            return dict(username=username)
        try:
            key = store.read(
                url, username, prompt=cls.prompt(url, request.get('remote', '')),
                waiting=lambda method: waiting(cls.waiting(url, method)),
            )
        except KeychainError as error:
            return dict(error='not approved' if error.needs_user else str(error))
        except SecurityKeyError as error:
            return dict(error=str(error))
        if not key:
            return dict(error='not approved')
        return dict(username=username, password=key)

    @classmethod
    def serve(cls, connection: socket.socket, store: Callable[[], ProtectedKeychainStore]) -> None:
        connection.settimeout(cls.TIMEOUT)

        def send(message: dict[str, str]) -> None:
            connection.sendall(cls.encode(dict(message, host=cls.host(), version=cls.VERSION)))

        def waiting(message: str) -> None:
            try:
                send(dict(waiting=message))
            except OSError:  # The remote machine stopped waiting, but the user may still approve.
                pass

        request = next(cls.messages(connection), {})
        try:
            response = cls.handle(request, store(), waiting)
        except Exception as error:  # Including SecurityKeyError when this Mac can't use the protected store.
            response = dict(error=str(error) or type(error).__name__)
        # A record of what was asked for, and whether it was sent. Never the key.
        sys.stderr.write('{} {} {} for {}: {}\n'.format(
            time.strftime('%Y-%m-%d %H:%M:%S'), request.get('action'), request.get('url'),
            request.get('remote', 'a remote machine'), response.get('error', 'sent'),
        ))
        send(response)

    @classmethod
    def serve_launchd(cls, store: Callable[[], ProtectedKeychainStore]) -> None:
        """Answer the connection launchd accepted, which is this process's stdin, stdout and stderr."""
        connection = socket.socket(fileno=os.dup(0))
        # Keep everything else, including the keychain helper, which inherits them, from writing into the socket.
        null = os.open(os.devnull, os.O_RDONLY)
        log_file = os.open(os.path.expanduser(cls.LOG), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.dup2(null, 0)
        os.dup2(log_file, 1)
        os.dup2(log_file, 2)
        with connection:
            cls.serve(connection, store)

    @classmethod
    def launch_agent(cls, program: list[str], working_directory: str) -> dict[str, object]:
        return dict(
            Label=cls.LABEL,
            ProgramArguments=program,
            WorkingDirectory=working_directory,
            inetdCompatibility=dict(Wait=False),
            Sockets=dict(Listeners=dict(SockPathName=os.path.expanduser(cls.LOCAL_SOCKET), SockPathMode=0o600)),
        )

    @classmethod
    def install(cls, program: list[str], working_directory: str) -> None:
        """Have launchd run `program` to answer each connection to the agent's socket."""
        path = os.path.expanduser(cls.LAUNCH_AGENT)
        cls.uninstall()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as file:
            plistlib.dump(cls.launch_agent(program, working_directory), file)
        subprocess.run(['launchctl', 'bootstrap', 'gui/{}'.format(os.getuid()), path], check=True, capture_output=True)

    @classmethod
    def uninstall(cls) -> None:
        subprocess.run(['launchctl', 'bootout', 'gui/{}/{}'.format(os.getuid(), cls.LABEL)], capture_output=True)
        for path in (cls.LAUNCH_AGENT, cls.LOCAL_SOCKET):
            try:
                os.unlink(os.path.expanduser(path))
            except FileNotFoundError:
                pass
