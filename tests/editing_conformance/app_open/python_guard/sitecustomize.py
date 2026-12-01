"""Fail closed on IP sockets in Python children of the conformance harness."""
import socket

_connect = socket.socket.connect
_connect_ex = socket.socket.connect_ex
_sendto = socket.socket.sendto
_sendmsg = socket.socket.sendmsg


def connect(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        raise OSError('app-open network denied')
    return _connect(self, address)


def connect_ex(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        raise OSError('app-open network denied')
    return _connect_ex(self, address)


def sendto(self, *args):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        raise OSError('app-open network denied')
    return _sendto(self, *args)


def sendmsg(self, *args):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        raise OSError('app-open network denied')
    return _sendmsg(self, *args)


def deny_dns(*args, **kwargs):
    raise OSError('app-open network denied')


socket.socket.connect = connect
socket.socket.connect_ex = connect_ex
socket.getaddrinfo = deny_dns

socket.socket.sendto = sendto
socket.socket.sendmsg = sendmsg
