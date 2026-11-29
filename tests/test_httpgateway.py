"""
Tests for the http gateway.

Pyro - Python Remote Objects.  Copyright by Irmen de Jong (irmen@razorvine.net).
"""

import pytest
import json
import threading
from wsgiref.util import setup_testing_defaults
import io
import Pyro5.utils.httpgateway
import Pyro5.errors
import Pyro5.core
from Pyro5.nameserver import NameServer


class WSGITestBase:
    """Helper class for wsgi unit-tests. Provides up a simple interface to make requests
    as though they came through a wsgi interface from a user."""

    def __init__(self):
        """Set up a fresh testing environment before each test."""
        self.cookies = []

    def request(self, application, url, query_string="", post_data=b""):
        """Hand a request to the application as if sent by a client.
        @param application: The callable wsgi application to test.
        @param url: The URL to make the request against.
        @param query_string: Url parameters.
        @param post_data: bytes to post."""
        self.response_started = False
        method = 'POST' if post_data else 'GET'
        temp = io.BytesIO(post_data)
        environ = {
            'PATH_INFO': url,
            'REQUEST_METHOD': method,
            'CONTENT_LENGTH': len(post_data),
            'QUERY_STRING': query_string,
            'wsgi.input': temp,
        }
        if method == "POST":
            environ["CONTENT_TYPE"] = "application/x-www-form-urlencoded"
        setup_testing_defaults(environ)
        if self.cookies:
            environ['HTTP_COOKIE'] = ';'.join(self.cookies)
        response = b''
        for ret in application(environ, self._start_response):
            assert self.response_started
            response += ret
        temp.close()
        return response

    def _start_response(self, status, headers):
        """A callback passed into the application, to simulate a wsgi
        environment.

        @param status: The response status of the application ("200", "404", etc)
        @param headers: Any headers to begin the response with.
        """
        assert not self.response_started
        self.response_started = True
        self.status = status
        self.headers = headers
        for header in headers:
            # Parse out any cookies and save them to send with later requests.
            if header[0] == 'Set-Cookie':
                var = header[1].split(';', 1)
                if len(var) > 1 and var[1][0:9] == ' Max-Age=':
                    if int(var[1][9:]) > 0:
                        # An approximation, since our cookies never expire unless
                        # explicitly deleted (by setting Max-Age=0).
                        self.cookies.append(var[0])
                    else:
                        index = self.cookies.index(var[0])
                        self.cookies.pop(index)

    def new_session(self):
        """Start a new session (or pretend to be a different user) by deleting
        all current cookies."""
        self.cookies = []


@pytest.fixture(scope="module")
def wsgiserver():
    # a bit of hackery to avoid having to launch a live name server
    class NameServerDummyProxy(NameServer):
        def __init__(self):
            super(NameServerDummyProxy, self).__init__()
            self._pyroUri = Pyro5.core.URI("PYRO:dummy12345@localhost:59999")
            self.register("http.ObjectName", "PYRO:dummy12345@localhost:59999")

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            pass

        def __call__(self, *args, **kwargs):
            return ["Name1", "Name2", "Name3"]

        def _pyroInvokeBatch(self, calls, oneway=False):
            return ["Name1"]

        def _pyroClaimOwnership(self):
            pass

    ws = WSGITestBase()
    old_get_ns = Pyro5.utils.httpgateway.get_nameserver
    Pyro5.utils.httpgateway.get_nameserver = lambda: NameServerDummyProxy()
    Pyro5.config.COMMTIMEOUT = 0.3
    yield ws
    Pyro5.utils.httpgateway.get_nameserver = old_get_ns
    Pyro5.config.COMMTIMEOUT = 0.0


class TestHttpGateway:

    def teardown_class(self):
        Pyro5.config.SERIALIZER = "serpent"

    def test_params(self):
        multiparams = {
            "first": [1],
            "second": [1, 2, 3],
            "third": 42
        }
        checkparams = {
            "first": 1,
            "second": [1, 2, 3],
            "third": 42
        }
        params = Pyro5.utils.httpgateway.singlyfy_parameters(multiparams)
        assert checkparams == params
        params = Pyro5.utils.httpgateway.singlyfy_parameters(multiparams)
        assert checkparams == params

    def test_redirect(self, wsgiserver):
        result = wsgiserver.request(Pyro5.utils.httpgateway.pyro_app, "/")
        assert wsgiserver.status == "302 Found"
        assert wsgiserver.headers == [('Location', '/pyro/')]
        assert result == b""

    def test_webpage(self, wsgiserver):
        result = wsgiserver.request(Pyro5.utils.httpgateway.pyro_app, "/pyro/")
        assert wsgiserver.status == "200 OK"
        assert result.startswith(b"<!DOCTYPE html>")
        assert len(result) > 1000

    def test_methodCallGET(self, wsgiserver):
        result = wsgiserver.request(Pyro5.utils.httpgateway.pyro_app, "/pyro/http.ObjectName/method", query_string="param=42&param2=hello")
        # the call will result in a communication error because the dummy uri points to something that is not available
        assert wsgiserver.status == "500 Internal Server Error"
        j = json.loads(result.decode("utf-8"))
        assert j["__exception__"]
        assert j["__class__"] == "Pyro5.errors.CommunicationError"

    def test_methodCallPOST(self, wsgiserver):
        result = wsgiserver.request(Pyro5.utils.httpgateway.pyro_app, "/pyro/http.ObjectName/method", post_data=b"param=42&param2=hello")
        # the call will result in a communication error because the dummy uri points to something that is not available
        assert wsgiserver.status == "500 Internal Server Error"
        j = json.loads(result.decode("utf-8"))
        assert j["__exception__"]
        assert j["__class__"] == "Pyro5.errors.CommunicationError"

    def test_nameDeniedPattern(self, wsgiserver):
        result = wsgiserver.request(Pyro5.utils.httpgateway.pyro_app, "/pyro/Pyro.NameServer/method")
        # the call will result in a access denied error because the uri points to a non-exposed name
        assert wsgiserver.status == "403 Forbidden"

    def test_nameDeniedNotRegistered(self, wsgiserver):
        result = wsgiserver.request(Pyro5.utils.httpgateway.pyro_app, "/pyro/http.NotRegisteredName/method")
        # the call will result in a communication error because the dummy uri points to something that is not registered
        assert wsgiserver.status == "500 Internal Server Error"
        j = json.loads(result.decode("utf-8"))
        assert j["__exception__"]
        assert j["__class__"] == "Pyro5.errors.NamingError"

    def test_exposedPattern(self):
        assert Pyro5.utils.httpgateway.pyro_app.ns_regex == r"http\."


METADATA = {"methods": {"echo", "error"}, "attrs": {"prop"}, "oneway": set()}


class FakeNameServer:
    """Controllable name server: maps object names to uris and can be made to fail lookups."""

    def __init__(self, registrations):
        self.registrations = {name: Pyro5.core.URI(uri) for name, uri in registrations.items()}
        self.fail_lookups = False
        self.lookup_log = []

    def lookup(self, name, return_metadata=False):
        self.lookup_log.append(name)
        if self.fail_lookups:
            raise Pyro5.errors.NamingError("nameserver lookup forced to fail")
        try:
            return self.registrations[name]
        except KeyError:
            raise Pyro5.errors.NamingError("unknown name: " + name)


class FakeProxy:
    """Stand-in for Pyro5.client.Proxy used by the gateway tests."""

    instances = []
    bind_fail_uris = set()
    call_log = []
    block_in_call = None          # optional threading.Event to hold a call until it is set
    call_entered = None           # threading.Event set once a call starts
    call_fail = False

    def __init__(self, uri):
        self._pyroUri = uri
        self._pyroMethods = set(METADATA["methods"])
        self._pyroAttrs = set(METADATA["attrs"])
        self._pyroOneway = set(METADATA["oneway"])
        self._pyroRawWireResponse = False
        self.bound = False
        self.metadata_seeded = None
        FakeProxy.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def _pyroBind(self):
        if str(self._pyroUri) in FakeProxy.bind_fail_uris:
            raise Pyro5.errors.CommunicationError("bind rejected for " + str(self._pyroUri))
        self.bound = True
        return True

    def _pyroGetMetadata(self, objectId=None, known_metadata=None):
        if known_metadata:
            self.metadata_seeded = known_metadata
            self._pyroMethods = set(known_metadata["methods"])
            self._pyroAttrs = set(known_metadata["attrs"])
            self._pyroOneway = set(known_metadata["oneway"])

    def __getattr__(self, name):
        if name.startswith("_pyro"):
            raise AttributeError(name)

        def remote_method(**kwargs):
            FakeProxy.call_log.append((str(self._pyroUri), name, kwargs))
            if FakeProxy.block_in_call is not None:
                FakeProxy.call_entered.set()
                FakeProxy.block_in_call.wait(timeout=5)
            if FakeProxy.call_fail:
                raise Pyro5.errors.PyroError("remote call forced to fail")
            return FakeWireMessage(self._pyroUri)

        return remote_method


class FakeWireMessage:
    def __init__(self, uri):
        self.flags = 0
        self.data = json.dumps({"served_by": str(uri)}).encode("utf-8")


@pytest.fixture
def publication_env(monkeypatch):
    gw = Pyro5.utils.httpgateway
    gw.publications.clear()
    FakeProxy.instances = []
    FakeProxy.bind_fail_uris = set()
    FakeProxy.call_log = []
    FakeProxy.block_in_call = None
    FakeProxy.call_entered = threading.Event()
    FakeProxy.call_fail = False
    monkeypatch.setattr(gw.client, "Proxy", FakeProxy)
    nameserver = FakeNameServer({"http.ObjectName": "PYRO:obj1@localhost:1111"})
    monkeypatch.setattr(gw, "get_nameserver", lambda: nameserver)
    old_key = gw.pyro_app.gateway_key
    old_methods = gw.pyro_app.allowed_http_methods
    yield gw, nameserver
    gw.pyro_app.gateway_key = old_key
    gw.pyro_app.allowed_http_methods = old_methods
    gw.publications.clear()


class TestPublicationRegistry:

    def test_first_publication_verifies_and_activates(self, publication_env):
        gw, nameserver = publication_env
        published = gw.publications.resolve("http.ObjectName", nameserver)
        try:
            assert published.generation == 1
            assert str(published.uri) == "PYRO:obj1@localhost:1111"
            assert published.methods == frozenset(("echo", "error"))
            # the candidate must have been verified by actually binding a proxy
            assert len(FakeProxy.instances) == 1
            assert FakeProxy.instances[0].bound
            status = gw.publications.status()
            assert status["active"]["http.ObjectName"]["generation"] == 1
            assert status["switch_count"] == 0
        finally:
            gw.publications.release(published)

    def test_unchanged_uri_reuses_generation(self, publication_env):
        gw, nameserver = publication_env
        p1 = gw.publications.resolve("http.ObjectName", nameserver)
        gw.publications.release(p1)
        p2 = gw.publications.resolve("http.ObjectName", nameserver)
        try:
            assert p1 is p2
            assert p2.generation == 1
            # no second verification proxy needed for an unchanged registration
            assert len(FakeProxy.instances) == 1
        finally:
            gw.publications.release(p2)

    def test_switch_activates_new_generation_only_after_successful_bind(self, publication_env):
        gw, nameserver = publication_env
        old = gw.publications.resolve("http.ObjectName", nameserver)
        gw.publications.release(old)
        # name server now points at a new backend uri
        nameserver.registrations["http.ObjectName"] = Pyro5.core.URI("PYRO:obj2@localhost:2222")
        new = gw.publications.resolve("http.ObjectName", nameserver)
        try:
            assert new.generation == 2
            assert str(new.uri) == "PYRO:obj2@localhost:2222"
            # the old generation is still retained internally while it could be in flight
            internal_status = gw.publications._retired["http.ObjectName"]
            assert [p.generation for p in internal_status] == [1]
            gw.publications.release(new)
            # once nothing is in flight any more, status reporting prunes the retired generation
            status = gw.publications.status()
            assert status["active"]["http.ObjectName"]["generation"] == 2
            assert status["switch_count"] == 1
            assert "http.ObjectName" not in status["retired"]
        finally:
            pass

    def test_failed_verification_keeps_old_generation(self, publication_env):
        gw, nameserver = publication_env
        old = gw.publications.resolve("http.ObjectName", nameserver)
        gw.publications.release(old)
        nameserver.registrations["http.ObjectName"] = Pyro5.core.URI("PYRO:bad@localhost:3333")
        FakeProxy.bind_fail_uris.add("PYRO:bad@localhost:3333")
        served = gw.publications.resolve("http.ObjectName", nameserver)
        try:
            assert served is old
            assert served.generation == 1
            assert str(served.uri) == "PYRO:obj1@localhost:1111"
            status = gw.publications.status()
            assert status["active"]["http.ObjectName"]["generation"] == 1
            assert status["switch_count"] == 0
            assert "http.ObjectName" not in status["retired"]
        finally:
            gw.publications.release(served)

    def test_failed_verification_without_active_generation_raises(self, publication_env):
        gw, nameserver = publication_env
        FakeProxy.bind_fail_uris.add("PYRO:obj1@localhost:1111")
        with pytest.raises(Pyro5.errors.CommunicationError):
            gw.publications.resolve("http.ObjectName", nameserver)
        assert "http.ObjectName" not in gw.publications.status()["active"]

    def test_lookup_failure_falls_back_to_active_generation(self, publication_env):
        gw, nameserver = publication_env
        old = gw.publications.resolve("http.ObjectName", nameserver)
        gw.publications.release(old)
        nameserver.fail_lookups = True
        served = gw.publications.resolve("http.ObjectName", nameserver)
        try:
            assert served is old
        finally:
            gw.publications.release(served)

    def test_lookup_failure_without_active_generation_raises(self, publication_env):
        gw, nameserver = publication_env
        nameserver.fail_lookups = True
        with pytest.raises(Pyro5.errors.NamingError):
            gw.publications.resolve("http.ObjectName", nameserver)

    def test_retired_generation_retained_until_inflight_finishes(self, publication_env):
        gw, nameserver = publication_env
        in_flight = gw.publications.resolve("http.ObjectName", nameserver)
        # switch while a request is still running on the old generation
        nameserver.registrations["http.ObjectName"] = Pyro5.core.URI("PYRO:obj2@localhost:2222")
        new = gw.publications.resolve("http.ObjectName", nameserver)
        gw.publications.release(new)
        status = gw.publications.status()
        retired = status["retired"]["http.ObjectName"]
        assert retired[0]["generation"] == 1
        assert retired[0]["in_flight"] == 1
        # the in-flight request still holds the exact object it started on
        assert in_flight.generation == 1
        gw.publications.release(in_flight)
        status = gw.publications.status()
        assert "http.ObjectName" not in status["retired"]
        assert status["active"]["http.ObjectName"]["generation"] == 2

    def test_concurrent_resolves_activate_single_generation(self, publication_env):
        gw, nameserver = publication_env
        results = []
        errors = []

        def worker():
            try:
                published = gw.publications.resolve("http.ObjectName", nameserver)
                results.append(published)
            except Exception as x:
                errors.append(x)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        assert len(results) == 8
        assert all(p.generation == 1 for p in results)
        for p in results:
            gw.publications.release(p)

    def test_concurrent_switches_keep_inflight_accounting_consistent(self, publication_env):
        gw, nameserver = publication_env
        stop = threading.Event()
        errors = []
        uris = [Pyro5.core.URI("PYRO:obj%d@localhost:%d" % (i, 1000 + i)) for i in range(5)]
        def request_worker():
            while not stop.is_set():
                try:
                    published = gw.publications.resolve("http.ObjectName", nameserver)
                    assert published.in_flight >= 1
                    gw.publications.release(published)
                except Exception as x:  # pragma: no cover - diagnostic only
                    errors.append(x)

        def switch_worker():
            for uri in uris:
                nameserver.registrations["http.ObjectName"] = uri
                # give request workers a chance to observe the new registration
                threading.Event().wait(0.01)

        workers = [threading.Thread(target=request_worker) for _ in range(4)]
        for t in workers:
            t.start()
        switcher = threading.Thread(target=switch_worker)
        switcher.start()
        switcher.join()
        stop.set()
        for t in workers:
            t.join()
        assert not errors
        # every generation ends with zero in-flight requests once all workers stopped
        status = gw.publications.status()
        assert status["active"]["http.ObjectName"]["in_flight"] == 0
        assert status["active"]["http.ObjectName"]["uri"] == str(uris[-1])
        assert all(p["in_flight"] == 0 for p in status["retired"].get("http.ObjectName", []))
        # five distinct uri updates after the initial activation = five switches
        assert status["switch_count"] == 5
        assert gw.publications._generations["http.ObjectName"] == 6
        # direct registry counters must all be back to zero as well
        for published in gw.publications._active.values():
            assert published.in_flight == 0
        for retired in gw.publications._retired.values():
            assert all(p.in_flight == 0 for p in retired)


class TestGatewayGenerations:

    def test_request_served_by_verified_generation_and_header(self, publication_env):
        gw, _ = publication_env
        ws = WSGITestBase()
        result = ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo", query_string="message=hi")
        assert ws.status == "200 OK"
        headers = dict(ws.headers)
        assert headers["X-Pyro-Generation"] == "1"
        assert "X-Pyro-Correlation-Id" in headers
        assert json.loads(result.decode("utf-8"))["served_by"] == "PYRO:obj1@localhost:1111"
        # request proxy was seeded with the metadata captured during verification
        assert FakeProxy.instances[-1].metadata_seeded["methods"] == {"echo", "error"}

    def test_subsequent_requests_stay_on_generation_until_registration_changes(self, publication_env):
        gw, nameserver = publication_env
        ws = WSGITestBase()
        ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo")
        ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo")
        assert dict(ws.headers)["X-Pyro-Generation"] == "1"
        nameserver.registrations["http.ObjectName"] = Pyro5.core.URI("PYRO:obj2@localhost:2222")
        result = ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo")
        assert dict(ws.headers)["X-Pyro-Generation"] == "2"
        assert json.loads(result.decode("utf-8"))["served_by"] == "PYRO:obj2@localhost:2222"
        assert [uri for uri, _, _ in FakeProxy.call_log] == [
            "PYRO:obj1@localhost:1111",
            "PYRO:obj1@localhost:1111",
            "PYRO:obj2@localhost:2222",
        ]

    def test_request_uses_old_backend_when_new_one_fails_verification(self, publication_env):
        gw, nameserver = publication_env
        ws = WSGITestBase()
        ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo")
        nameserver.registrations["http.ObjectName"] = Pyro5.core.URI("PYRO:bad@localhost:3333")
        FakeProxy.bind_fail_uris.add("PYRO:bad@localhost:3333")
        result = ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo")
        assert dict(ws.headers)["X-Pyro-Generation"] == "1"
        assert json.loads(result.decode("utf-8"))["served_by"] == "PYRO:obj1@localhost:1111"

    def test_inflight_request_pinned_to_old_generation(self, publication_env):
        gw, nameserver = publication_env
        ws = WSGITestBase()
        block = threading.Event()
        FakeProxy.block_in_call = block
        FakeProxy.call_entered = threading.Event()

        def slow_request():
            return ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo")

        thread = threading.Thread(target=slow_request)
        thread.start()
        FakeProxy.call_entered.wait(timeout=5)
        # while the first request is in flight, point the name at a new backend
        nameserver.registrations["http.ObjectName"] = Pyro5.core.URI("PYRO:obj2@localhost:2222")
        block.set()
        thread.join()
        result = ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo")
        # the slow call finished on gen 1, the next new call is on gen 2
        assert FakeProxy.call_log[0][0] == "PYRO:obj1@localhost:1111"
        assert json.loads(result.decode("utf-8"))["served_by"] == "PYRO:obj2@localhost:2222"

    def test_status_endpoint_reports_generations(self, publication_env):
        gw, _ = publication_env
        ws = WSGITestBase()
        ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo")
        result = ws.request(gw.pyro_app, "/pyro/$status")
        assert ws.status == "200 OK"
        status = json.loads(result.decode("utf-8"))
        active = status["active"]["http.ObjectName"]
        assert active["generation"] == 1
        assert active["uri"] == "PYRO:obj1@localhost:1111"
        assert active["in_flight"] == 0
        assert status["exposed_name_pattern"] == r"http\."
        assert status["allowed_http_methods"] == ["GET", "POST"]
        assert status["switch_count"] == 0

    def test_status_endpoint_post_not_allowed(self, publication_env):
        gw, _ = publication_env
        ws = WSGITestBase()
        ws.request(gw.pyro_app, "/pyro/$status", post_data=b"x=1")
        assert ws.status == "405 Method Not Allowed"

    def test_status_endpoint_requires_gateway_key(self, publication_env):
        gw, _ = publication_env
        gw.pyro_app.gateway_key = b"secret"
        ws = WSGITestBase()
        ws.request(gw.pyro_app, "/pyro/$status")
        assert ws.status == "403 Forbidden"
        ws2 = WSGITestBase()
        environ = {
            'PATH_INFO': "/pyro/$status",
            'REQUEST_METHOD': "GET",
            'QUERY_STRING': "",
            'CONTENT_LENGTH': 0,
            'HTTP_X_PYRO_GATEWAY_KEY': "secret",
            'wsgi.input': io.BytesIO(b""),
        }
        setup_testing_defaults(environ)
        ws2.response_started = False
        response = b""
        for chunk in gw.pyro_app(environ, ws2._start_response):
            response += chunk
        assert ws2.status == "200 OK"
        assert b"active" in response

    def test_configured_http_method_rules_enforced(self, publication_env):
        gw, _ = publication_env
        gw.pyro_app.allowed_http_methods = frozenset(("POST",))
        ws = WSGITestBase()
        ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo")
        assert ws.status == "405 Method Not Allowed"
        result = ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo", post_data=b"message=hi")
        assert ws.status == "200 OK"
        assert json.loads(result.decode("utf-8"))["served_by"] == "PYRO:obj1@localhost:1111"

    def test_unverified_name_still_returns_json_500(self, publication_env):
        gw, nameserver = publication_env
        FakeProxy.bind_fail_uris.add("PYRO:obj1@localhost:1111")
        ws = WSGITestBase()
        result = ws.request(gw.pyro_app, "/pyro/http.ObjectName/echo")
        assert ws.status == "500 Internal Server Error"
        body = json.loads(result.decode("utf-8"))
        assert body["__exception__"]
        assert body["__class__"] == "Pyro5.errors.CommunicationError"
