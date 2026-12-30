# SPDX-License-Identifier: GPL-2.0-or-later
"""Logging in to a JVC projector's control port (TCP 20554).

The projector greets with PJ_OK, the controller answers PJREQ within 5 s, with
its network password when one is set, and the projector says PJACK, or PJNAK
when the password is missing or not accepted.

The password goes in one of two forms:
    plain   PJREQ_<password>                       NZ9 and its generation
    hashed  PJREQ_<sha256(password + "JVCKWPJ")>   NZ900 / NZ800 (lower case hex)
The projector tells its model only once logged in, and greets the same way
whichever it wants, so the form is found by trying: plain, then hashed. The
hashed form is from pyjvcprojector (Home Assistant's library), not from JVC's
own document, and not tried on a projector yet.
"""
import hashlib

GREETING, ACK, NAK, REQ = b"PJ_OK", b"PJACK", b"PJNAK", b"PJREQ"
SALT = "JVCKWPJ"
FORMS = ("plain", "hashed")


class LoginError(Exception):
    """The projector answered, and did not let us in."""


def request(password, form="plain"):
    if not password:
        return REQ
    if form == "hashed":
        return REQ + b"_" + hashlib.sha256((password + SALT).encode()).hexdigest().encode()
    return REQ + b"_" + password.encode()


def _five(sock):
    got = b""
    while len(got) < 5:
        more = sock.recv(5 - len(got))
        if not more:
            raise ConnectionResetError("the projector closed the connection while logging in")
        got += more
    return got


class Login:
    """One projector's logins. `form` is the one it took last, tried first."""

    def __init__(self, password=None):
        self.password, self.form = password or None, "plain"

    def __call__(self, sock):
        """The handshake on a fresh connection. LoginError when refused, OSError
        when the connection fails; one closed upon the first refusal makes the
        next connection start with the other form."""
        got = _five(sock)
        if got != GREETING:
            raise LoginError(f"Projector did not reply with correct PJ_OK greeting: {got}")
        first = self.form
        for form in (first, *(f for f in FORMS if f != first)) if self.password else (first,):
            try:
                sock.sendall(request(self.password, form))
                got = _five(sock)
            except OSError:
                self.form = form
                raise
            if got == ACK:
                self.form = form
                return
            if got != NAK:
                raise LoginError(f"Exception with PJACK: {got}")
        raise LoginError("the projector does not accept the network password (sent plain and hashed)"
                         if self.password else "the projector wants its network password, and none is set")
