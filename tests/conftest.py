import socket

import pytest

LOCAL_HOSTS = ('localhost', '127.0.0.1', '::1')


@pytest.fixture(autouse=True)
def network_attempts(request, monkeypatch):
    """
    The tests of the IBM Cloud provider must never reach a network: they use fake clients, and, for the SDK of Object
    Storage, a network that is replaced. A test that connects to a host that is not localhost (or resolves its name) fails,
    even if the code that does it catches the error. The attempts are in the list that this fixture returns, which a test
    of the guard itself empties.
    """
    attempts = []
    if not request.module.__name__.startswith('test_ibm'):
        yield attempts
        return

    def refuse(call, host):
        # No host (a passive address) and a path (AF_UNIX) are local
        if host is not None and str(host) not in LOCAL_HOSTS:
            attempts.append(f'{call} {host}')
            raise AssertionError(f'A test of the IBM Cloud provider reached the network: {call} {host}')

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_getaddrinfo = socket.getaddrinfo

    def connect(self, address):
        refuse('connect', address[0] if isinstance(address, tuple) else None)
        return original_connect(self, address)

    def connect_ex(self, address):
        refuse('connect_ex', address[0] if isinstance(address, tuple) else None)
        return original_connect_ex(self, address)

    def getaddrinfo(host, *args, **kwargs):
        refuse('getaddrinfo', host)
        return original_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, 'connect', connect)
    monkeypatch.setattr(socket.socket, 'connect_ex', connect_ex)
    monkeypatch.setattr(socket, 'getaddrinfo', getaddrinfo)
    yield attempts
    assert not attempts, f'The test reached the network outside localhost: {attempts}'
