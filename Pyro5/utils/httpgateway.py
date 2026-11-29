"""
HTTP gateway: connects the web browser's world of javascript+http and Pyro.
Creates a stateless HTTP server that essentially is a proxy for the Pyro objects behind it.
It exposes the Pyro objects through a HTTP interface and uses the JSON serializer,
so that you can immediately process the response data in the browser.

You can start this module as a script from the command line, to easily get a
http gateway server running:

  :command:`python -m Pyro5.utils.httpgateway`
  or simply: :command:`pyro5-httpgateway`

It is also possible to import the 'pyro_app' function and stick that into a WSGI
server of your choice, to have more control.

The javascript code in the web page of the gateway server works with the same-origin
browser policy because it is served by the gateway itself. If you want to access it
from scripts in different sites, you have to work around this or embed the gateway app
in your site. Non-browser clients that access the http api have no problems.
See the `http` example for two of such clients (node.js and python).

Pyro - Python Remote Objects.  Copyright by Irmen de Jong (irmen@razorvine.net).
"""

import sys
import re
import threading
import logging
import urllib.parse
import uuid
import json
from wsgiref.simple_server import make_server
from argparse import ArgumentParser
import traceback
from .. import __version__, config, errors, client, core, protocol, serializers, callcontext

__all__ = ["pyro_app", "main", "PublishedObject", "PublicationRegistry", "publications"]

log = logging.getLogger(__name__)
_nameserver = None


class PublishedObject:
    """
    A single published generation of a remote object behind the gateway.
    It records the uri that was resolved from the name server and the object
    metadata that was obtained while the uri was verified to be reachable.
    A generation is immutable once it has been activated: the uri and metadata
    never change, so a request that pinned this generation cannot suddenly be
    redirected to another remote object.
    """

    def __init__(self, name, generation, uri, metadata):
        self.name = name
        self.generation = generation
        self.uri = uri
        self.methods = frozenset(metadata["methods"])
        self.attrs = frozenset(metadata["attrs"])
        self.oneway = frozenset(metadata["oneway"])
        self.in_flight = 0

    def metadata(self):
        return {"methods": set(self.methods), "attrs": set(self.attrs), "oneway": set(self.oneway)}

    def as_dict(self):
        return {
            "name": self.name,
            "generation": self.generation,
            "uri": str(self.uri),
            "methods": sorted(self.methods),
            "attributes": sorted(self.attrs),
            "in_flight": self.in_flight,
        }


class PublicationRegistry:
    """
    Keeps track of the activated generations of the remote objects exposed
    through the gateway.

    A new name server registration (a changed uri) is only activated after the
    candidate uri has been successfully verified: both the name server lookup
    and a proxy bind against the actual remote object must succeed. If the
    verification fails, the previously activated generation keeps serving all
    requests. Every request pins the generation it obtained, so an in-flight
    request always finishes against the object it started on, and a new request
    never gets routed to a different object halfway through.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._active = {}          # object name -> PublishedObject of the active generation
        self._retired = {}         # object name -> list of retired generations still in use
        self._generations = {}     # object name -> monotonically increasing generation counter
        self._switch_count = 0     # total number of successful generation activations

    def clear(self):
        """Forget all publications (mainly useful in tests)."""
        with self._lock:
            self._active.clear()
            self._retired.clear()
            self._generations.clear()
            self._switch_count = 0

    def resolve(self, name, nameserver):
        """
        Resolve the object name to a verified, activated generation and pin it
        for the duration of a request (call release() afterwards).

        The name server is queried for the current uri. If it differs from the
        active generation, the candidate uri is first verified by binding a
        proxy to it. Only when that succeeds is the new generation activated.
        On any verification failure the previous generation remains active and
        is used instead. When no working generation exists yet, the error from
        the lookup or verification is raised.
        """
        with self._lock:
            active = self._active.get(name)
        try:
            uri = nameserver.lookup(name)
        except errors.PyroError:
            if active is not None:
                log.warning("name server lookup of %r failed, staying on generation %d", name, active.generation)
                return self._acquire(active)
            raise
        if active is not None and uri == active.uri:
            # registration unchanged; reuse the verified generation
            return self._acquire(active)
        try:
            metadata = self._verify_candidate(uri)
        except errors.PyroError:
            if active is not None:
                log.warning("verification of new uri %s for %r failed, "
                            "staying on generation %d", uri, name, active.generation)
                return self._acquire(active)
            raise
        return self._activate(name, uri, metadata)

    @staticmethod
    def _verify_candidate(uri):
        """
        Verify that the actual remote object behind the candidate uri is
        reachable: bind a proxy to it and capture its metadata. The connection
        is released again; requests later create their own proxy on the same
        verified uri.
        """
        with client.Proxy(uri) as proxy:
            proxy._pyroBind()
            return {"methods": set(proxy._pyroMethods),
                    "attrs": set(proxy._pyroAttrs),
                    "oneway": set(proxy._pyroOneway)}

    def _activate(self, name, uri, metadata):
        with self._lock:
            # Re-check under the lock: another request may have activated this uri concurrently.
            active = self._active.get(name)
            if active is not None and uri == active.uri:
                return self._acquire(active)
            generation = self._generations.get(name, 0) + 1
            self._generations[name] = generation
            published = PublishedObject(name, generation, uri, metadata)
            if active is not None:
                self._retired.setdefault(name, []).append(active)
                self._switch_count += 1
                log.info("activating generation %d of %r at %s (previous generation %d retained)",
                         generation, name, uri, active.generation)
            else:
                log.info("activating generation %d of %r at %s", generation, name, uri)
            self._active[name] = published
            return self._acquire(published)

    def _acquire(self, published):
        with self._lock:
            published.in_flight += 1
            return published

    def release(self, published):
        """Release a pinned generation; retired generations with no requests left are discarded."""
        with self._lock:
            published.in_flight -= 1
            if published.in_flight <= 0 and self._active.get(published.name) is not published:
                retired = self._retired.get(published.name)
                if retired and published in retired:
                    retired.remove(published)
                    if not retired:
                        del self._retired[published.name]
                    log.info("generation %d of %r retired (no requests in flight)",
                             published.generation, published.name)

    def status(self):
        """Return a serializable description of the actually enabled generations."""
        with self._lock:
            # discard retired generations whose requests have all finished
            for name in list(self._retired):
                remaining = [published for published in self._retired[name] if published.in_flight > 0]
                if remaining:
                    self._retired[name] = remaining
                else:
                    del self._retired[name]
            return {
                "switch_count": self._switch_count,
                "active": {name: published.as_dict() for name, published in sorted(self._active.items())},
                "retired": {
                    name: [published.as_dict() for published in retired]
                    for name, retired in sorted(self._retired.items())
                },
            }


# Registry of the published object generations exposed through the gateway.
publications = PublicationRegistry()


def get_nameserver():
    global _nameserver
    if not _nameserver:
        _nameserver = core.locate_ns()
    try:
        _nameserver.ping()
        return _nameserver
    except errors.ConnectionClosedError:
        _nameserver = None
        print("Connection with nameserver lost, reconnecting...")
        return get_nameserver()


def cors_response_header(header, cors):
    header.append(('Access-Control-Allow-Origin', cors))
    header.append(('Access-Control-Allow-Methods', 'GET, POST, OPTIONS'))
    header.append(('Access-Control-Allow-Headers', 'Content-Type'))
    return header

def invalid_request(start_response):
    """Called if invalid http method."""
    start_response('405 Method Not Allowed', cors_response_header([('Content-Type', 'text/plain')], pyro_app.cors))
    return [b'Error 405: Method Not Allowed']

def option_request(start_response):
    """OPTION Call with CORS"""
    start_response('200 OK', cors_response_header([('Content-Type', 'text/plain')], pyro_app.cors))
    return [b'200 OK']

def not_found(start_response):
    """Called if Url not found."""
    start_response('404 Not Found', cors_response_header([('Content-Type', 'text/plain')], pyro_app.cors))
    return [b'Error 404: Not Found']


def redirect(start_response, target):
    """Called to do a redirect"""
    start_response('302 Found', [('Location', target)])
    return []


index_page_template = """<!DOCTYPE html>
<html>
<head>
    <title>Pyro HTTP gateway</title>
    <style type="text/css">
    html {{ color: #202020; background-color: white; }}
    body {{ margin: 1em; }}
    table, th, td {{border: 1px solid #bbf; padding: 4px;}}
    table {{border-collapse: collapse;}}
    pre {{border: 1px solid #bbf; padding: 1ex; margin: 1ex; white-space: pre-wrap;}}
    #title-logo {{ float: left; margin: 0 1em 0 0; }}
    </style>
</head>
<body>
    <script>
    "use strict";
    async function pyro_call(name, method, params) {{
        // http header examples:
        //  "X-Pyro-Correlation-Id": "11112222-1111-2222-3333-222244449999"
        //  "X-Pyro-Gateway-Key": "secret-key"
        //  "X-Pyro-Options": "oneway"
        let api_url = name+"/"+method
        if(params) api_url += "?"+(new URLSearchParams(params).toString())
        document.getElementById("pyro_call").innerText = "GET "+api_url;
        await fetch(api_url, {{
            method: 'GET',
            headers: {{
                'Accept': 'application/json',
                'Content-Type': 'application/json' 
            }}
        }} )
        .then(async res => {{
            if(res.status>=400) {{
                const err =  "SERVER ERROR "+res.status+"\\n"+(await res.text())
                document.getElementById("pyro_response").innerText = err
                throw err
            }} else {{
                return res.json()
            }}
        }})
        .then(json_result => document.getElementById("pyro_response").innerText = JSON.stringify(json_result, null, 4))
    }}
    </script>
<div id="title-logo"><img src="http://pyro5.readthedocs.io/en/stable/_static/pyro.png"></div>
<div id="title-text">
<h1>Pyro HTTP gateway</h1>
<p>
    Use http+json to talk to Pyro objects.
    <a href="http://pyro5.readthedocs.io/en/stable/tipstricks.html#pyro-via-http-and-json">Docs.</a>
</p>
</div>
<p><em>Note: performance isn't maxed; each request uses a new Pyro proxy. The gateway does keep
track of the verified object generations (see the <code>$status</code> resource) so that backend
replacements are applied without mixing versions across requests.</em></p>
<h2>Currently exposed contents of name server on {hostname}:</h2>
<p>(Limited to 10 entries, exposed name pattern = '{ns_regex}')</p>
{name_server_contents_list}
<p>Name server examples: (these examples are working if you expose the Pyro.NameServer object)</p>
<ul>
<li><a href="javascript:void();" onclick="pyro_call('Pyro.NameServer','$meta'); return false;">Pyro.NameServer/$meta</a>
     -- gives meta info of the name server (methods)</li>
<li><a href="javascript:void();" onclick="pyro_call('Pyro.NameServer','list'); return false;">Pyro.NameServer/list</a>
     -- lists the contents of the name server</li>
<li><a href="javascript:void();"
       onclick="pyro_call('Pyro.NameServer','list', {{'prefix':'test.'}}); return false;">
       Pyro.NameServer/list?prefix=test.</a> -- lists the contents of the name server starting with 'test.'</li>
<li><a href="javascript:void();"
       onclick="pyro_call('Pyro.NameServer','lookup', {{'name':'Pyro.NameServer'}}); return false;">
       Pyro.NameServer/lookup?name=Pyro.NameServer</a> -- perform lookup method of the name server</li>
<li><a href="javascript:void();"
       onclick="pyro_call('Pyro.NameServer','lookup', {{'name':'test.echoserver'}}); return false;">
       Pyro.NameServer/lookup?name=test.echoserver</a> -- perform lookup method of the echo server</li>
</ul>
<p>Echoserver examples: (these examples are working if you expose the test.echoserver object)</p>
<ul>
<li><a href="javascript:void();" onclick="pyro_call('test.echoserver','error'); return false;">test.echoserver/error</a>
     -- perform error call on echoserver</li>
<li><a href="javascript:void();"
       onclick="pyro_call('test.echoserver','echo', {{'message':'Hi there, browser script!'}}); return false;">
       test.echoserver/echo?message=Hi there, browser script!</a> -- perform echo call on echoserver</li>
</ul>
<h2>Pyro response data (via Ajax):</h2>
Call: <pre id="pyro_call"> &nbsp; </pre>
Response: <pre id="pyro_response"> &nbsp; </pre>
<p>Pyro version: {pyro_version} &mdash; &copy; Irmen de Jong</p>
</body>
</html>
"""


def return_homepage(environ, start_response):
    try:
        nameserver = get_nameserver()
    except errors.NamingError as x:
        print("Name server error:", x)
        start_response('500 Internal Server Error', cors_response_header([('Content-Type', 'text/plain')], pyro_app.cors))
        return [b"Cannot connect to the Pyro name server. Is it running? Refresh page to retry."]
    start_response('200 OK', cors_response_header([('Content-Type', 'text/html')], pyro_app.cors))
    
    nslist = ["<table><tr><th>Name</th><th>methods</th><th>attributes (zero-param methods)</th></tr>"]
    names = sorted(list(nameserver.list(regex=pyro_app.ns_regex).keys())[:10])
    with client.BatchProxy(nameserver) as nsbatch:
        for name in names:
            nsbatch.lookup(name)
        for name, uri in zip(names, nsbatch()):
            attributes = "-"
            try:
                with client.Proxy(uri) as proxy:
                    proxy._pyroBind()
                    methods = " &nbsp; ".join(proxy._pyroMethods) or "-"
                    attributes = [
                        "<a href=\"javascript:void();\" onclick=\"pyro_call('{name}','{attribute}'); return false;\">{attribute}</a>"
                        .format(name=name, attribute=attribute)
                        for attribute in proxy._pyroAttrs
                    ]
                    attributes = " &nbsp; ".join(attributes) or "-"
            except errors.PyroError as x:
                stderr = environ["wsgi.errors"]
                print("ERROR getting metadata for {0}:".format(uri), file=stderr)
                traceback.print_exc(file=stderr)
                methods = "??error:%s??" % str(x)
            nslist.append(
                "<tr><td><a href=\"javascript:void();\" onclick=\"pyro_call('{name}','$meta'); "
                "return false;\">{name}</a></td><td>{methods}</td><td>{attributes}</td></tr>"
                .format(name=name, methods=methods, attributes=attributes))
    nslist.append("</table>")
    index_page = index_page_template.format(ns_regex=pyro_app.ns_regex,
                                            name_server_contents_list="".join(nslist),
                                            pyro_version=__version__,
                                            hostname=nameserver._pyroUri.location)
    return [index_page.encode("utf-8")]


def status_request(environ, start_response):
    """Report the actually enabled object generations. Only GET is allowed."""
    if environ.get("REQUEST_METHOD") != "GET":
        return invalid_request(start_response)
    if pyro_app.gateway_key:
        gateway_key = environ.get("HTTP_X_PYRO_GATEWAY_KEY", "")
        if gateway_key.encode("utf-8") != pyro_app.gateway_key:
            start_response('403 Forbidden', cors_response_header([('Content-Type', 'text/plain')], pyro_app.cors))
            return [b"403 Forbidden - incorrect gateway api key"]
    result = publications.status()
    result["exposed_name_pattern"] = pyro_app.ns_regex or None
    result["allowed_http_methods"] = sorted(pyro_app.allowed_http_methods)
    reply = json.dumps(result).encode("utf-8")
    start_response('200 OK', cors_response_header([
        ('Content-Type', 'application/json; charset=utf-8')
        ], pyro_app.cors))
    return [reply]


def process_pyro_request(environ, path, parameters, start_response):

    pyro_options = environ.get("HTTP_X_PYRO_OPTIONS", "").split(",")
    if not path:
        return return_homepage(environ, start_response)
    if path == "$status":
        return status_request(environ, start_response)
    matches = re.match(r"(.+)/(.+)", path)
    if not matches:
        return not_found(start_response)
    object_name, method = matches.groups()
    if pyro_app.gateway_key:
        gateway_key = environ.get("HTTP_X_PYRO_GATEWAY_KEY", "") or parameters.get("$key", "")
        gateway_key = gateway_key.encode("utf-8")
        if gateway_key != pyro_app.gateway_key:
            start_response('403 Forbidden', cors_response_header([('Content-Type', 'text/plain')], pyro_app.cors))
            return [b"403 Forbidden - incorrect gateway api key"]
        if "$key" in parameters:
            del parameters["$key"]
    if pyro_app.ns_regex and not re.match(pyro_app.ns_regex, object_name):
        start_response('403 Forbidden', cors_response_header([('Content-Type', 'text/plain')], pyro_app.cors))
        return [b"403 Forbidden - access to the requested object has been denied"]
    try:
        nameserver = get_nameserver()
        # Resolve and pin the verified active generation. A new name server registration
        # is only activated if lookup and proxy bind both succeed; otherwise we keep
        # using the previous generation. The pinned generation cannot change underneath
        # this request, so in-flight calls always finish on the object they started on.
        published = publications.resolve(object_name, nameserver)
    except Exception as x:
        return gateway_error_response(environ, path, parameters, start_response, x)
    try:
        header_corr_id = environ.get("HTTP_X_PYRO_CORRELATION_ID", "")
        if header_corr_id:
            callcontext.current_context.correlation_id = uuid.UUID(header_corr_id)  # use the correlation id from the request header
        else:
            callcontext.current_context.correlation_id = uuid.uuid4()  # set new correlation id
        try:
            with client.Proxy(published.uri) as proxy:
                if method == "$meta":
                    proxy._pyroGetMetadata()
                    result = {"methods": tuple(proxy._pyroMethods), "attributes": tuple(proxy._pyroAttrs)}
                    reply = json.dumps(result).encode("utf-8")
                    start_response('200 OK', json_response_headers(published))
                    return [reply]
                if "oneway" in pyro_options:
                    proxy._pyroOneway.add(method)
                # seed the metadata captured while verifying this generation,
                # so the request uses the same object interface that was validated
                proxy._pyroGetMetadata(known_metadata=published.metadata())
                proxy._pyroRawWireResponse = True   # we want to access the raw response json
                if method in proxy._pyroAttrs:
                    # retrieve the attribute
                    assert not parameters, "attribute lookup can't have query parameters"
                    msg = getattr(proxy, method)
                else:
                    # call the remote method
                    msg = getattr(proxy, method)(**parameters)

                if msg is None or "oneway" in pyro_options:
                    # was a oneway call, no response available
                    start_response('200 OK', json_response_headers(published))
                    return []
                elif msg.flags & protocol.FLAGS_EXCEPTION:
                    # got an exception response so send a 500 status
                    start_response('500 Internal Server Error', cors_response_header([
                      ('Content-Type', 'application/json; charset=utf-8')
                      ], pyro_app.cors))
                    return [msg.data]
                else:
                    # normal response
                    start_response('200 OK', json_response_headers(published))
                    return [msg.data]
        except Exception as x:
            # report the failure against the generation that actually served the request
            return gateway_error_response(environ, path, parameters, start_response, x, published)
    finally:
        publications.release(published)


def gateway_error_response(environ, path, parameters, start_response, error, published=None):
    """Translate a gateway error into the standard JSON 500 response."""
    stderr = environ["wsgi.errors"]
    print("ERROR handling {0} with params {1}:".format(path, parameters), file=stderr)
    traceback.print_exc(file=stderr)
    headers = [('Content-Type', 'application/json; charset=utf-8')]
    if published is not None:
        headers.append(('X-Pyro-Generation', str(published.generation)))
    start_response('500 Internal Server Error', cors_response_header(headers, pyro_app.cors))
    reply = json.dumps(serializers.SerializerBase.class_to_dict(error)).encode("utf-8")
    return [reply]


def json_response_headers(published):
    """Standard json response headers, including correlation id and the generation that served the call."""
    return cors_response_header([
        ('Content-Type', 'application/json; charset=utf-8'),
        ('X-Pyro-Correlation-Id', str(callcontext.current_context.correlation_id)),
        ('X-Pyro-Generation', str(published.generation)),
        ], pyro_app.cors)


def pyro_app(environ, start_response):
    """
    The WSGI app function that is used to process the requests.
    You can stick this into a wsgi server of your choice, or use the main() method
    to use the default wsgiref server.
    """
     
    config.SERIALIZER = "json"     # we only talk json through the http proxy
    config.COMMTIMEOUT = pyro_app.comm_timeout
    method = environ.get("REQUEST_METHOD")
    path = environ.get('PATH_INFO', '').lstrip('/')

    if not path:
        return redirect(start_response, "/pyro/")
        
    if path.startswith("pyro/"):
        if method == "OPTIONS":
            return option_request(start_response)
        if method in pyro_app.allowed_http_methods:
            parameters = singlyfy_parameters(urllib.parse.parse_qs(environ["QUERY_STRING"]))
            return process_pyro_request(environ, path[5:], parameters, start_response)
        return invalid_request(start_response)

    return not_found(start_response)


def singlyfy_parameters(parameters):
    """
    Makes a parsed querystring parameter dictionary into a dict where the values that
    are just a list of a single value, are converted to just that single value.
    """
    for key, value in parameters.items():
        if isinstance(value, (list, tuple)) and len(value) == 1:
            parameters[key] = value[0]
    return parameters


pyro_app.ns_regex = r"http\."
pyro_app.cors = ""
pyro_app.gateway_key = None
pyro_app.comm_timeout = config.COMMTIMEOUT
# HTTP methods that are allowed to reach the Pyro objects (OPTIONS is always handled separately).
pyro_app.allowed_http_methods = frozenset(("GET", "POST"))


def main(args=None):
    parser = ArgumentParser(description="Pyro http gateway command line launcher.")
    parser.add_argument("-H", "--host", default="localhost", help="hostname to bind server on (default=%(default)s)")
    parser.add_argument("-c", "--cors", default="*", help="Allow cross origin domain/url")
    parser.add_argument("-p", "--port", type=int, default=8080, help="port to bind server on (default=%(default)d)")
    parser.add_argument("-e", "--expose", default=pyro_app.ns_regex, help="a regex of object names to expose (default=%(default)s)")
    parser.add_argument("-g", "--gatewaykey", help="the api key to use to connect to the gateway itself")
    parser.add_argument("-t", "--timeout", type=float, default=pyro_app.comm_timeout,
                        help="Pyro timeout value to use (COMMTIMEOUT setting, default=%(default)f)")

    options = parser.parse_args(args)
    pyro_app.gateway_key = (options.gatewaykey or "").encode("utf-8")
    pyro_app.ns_regex = options.expose
    pyro_app.cors = options.cors
    pyro_app.comm_timeout = config.COMMTIMEOUT = options.timeout
    
    if pyro_app.ns_regex:
        print("Exposing objects with names matching: ", pyro_app.ns_regex)
    else:
        print("Warning: exposing all objects (no expose regex set)")
    try:
        ns = get_nameserver()
    except errors.PyroError:
        print("Not yet connected to a name server.")
    else:
        print("Connected to name server at: ", ns._pyroUri)
        
    server = make_server(options.host, options.port, pyro_app)
    print("Pyro HTTP gateway running on http://{0}:{1}/pyro/".format(*server.socket.getsockname()))
    server.serve_forever()
    server.server_close()
    return 0

        	
if __name__ == "__main__":
    sys.exit(main())
