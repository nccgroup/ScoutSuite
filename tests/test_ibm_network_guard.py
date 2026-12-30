import socket

import pytest


def test_a_connection_outside_localhost_is_refused_and_recorded(network_attempts):
    with pytest.raises(AssertionError, match='reached the network'):
        socket.create_connection(('cloud-object-storage.example.com', 443), timeout=1)
    with pytest.raises(AssertionError, match='reached the network'):
        socket.socket().connect(('192.0.2.1', 443))
    with pytest.raises(AssertionError, match='reached the network'):
        socket.socket().connect_ex(('192.0.2.1', 443))
    assert network_attempts == ['getaddrinfo cloud-object-storage.example.com', 'connect 192.0.2.1',
                                'connect_ex 192.0.2.1']
    # What was recorded is a failure of the test, unless the test of the guard says that it expected it
    network_attempts.clear()


def test_a_connection_to_localhost_is_not_refused(network_attempts):
    server = socket.socket()
    server.bind(('127.0.0.1', 0))
    server.listen(1)
    try:
        socket.create_connection(server.getsockname(), timeout=2).close()
        assert socket.socket().connect_ex(server.getsockname()) == 0
    finally:
        server.close()
    assert network_attempts == []
