"""
Pyjo.MCP.Client - Client of MCP
===============================
::

    from Pyjo.MCP.Client import Client

    client = Client('http://127.0.0.1:3000/mcp')
    tools = client.list_tools()['tools']

    # Or import the module, as in Google Python Style Guide

    import Pyjo.MCP.Client

    client = Pyjo.MCP.Client.new('http://127.0.0.1:3000/mcp', name='calculator-client')
    result = client.call_tool('add', {'a': 1, 'b': 2})
    print(result['structuredContent'])

    # Non-blocking
    client.call_tool_p('add', {'a': 1, 'b': 2}).then(lambda result: print(result['structuredContent'])).wait()

    # The transport stdio, of a server in a child process
    with Pyjo.MCP.Client.new(command=['python', 'calculator.py', 'stdio']) as client:
        print(client.call_tool('add', {'a': 1, 'b': 2})['structuredContent'])

:mod:`Pyjo.MCP.Client` is a client of the Model Context Protocol over
Streamable HTTP, of the revision :data:`Pyjo.MCP.PROTOCOL_VERSION` of the
specification, made with :mod:`Pyjo.UserAgent`. It sends what every request
carries, the ``_meta`` with the revision, the capabilities and the name of the
client, and the headers of MCP made from the body, ``MCP-Protocol-Version``,
``Mcp-Method``, ``Mcp-Name`` and the ``Mcp-Param-{name}`` of the
``x-mcp-header`` of a tool, and reads the response in JSON or in a stream of
events.

With a :attr:`~Pyjo_MCP_Client.command`, it speaks the transport stdio
instead: it runs the server in a child process of
:mod:`Pyjo.IOLoop.ChildProcess` at its first request, and sends the messages
to its standard input and reads them from its standard output, one on each
line, with :mod:`Pyjo.IOLoop.Messages`. The methods are the same for both
transports.

It is a client to test a server with and to start from, not an agent: it
caches nothing for the ``ttlMs`` of a result, and leaves the authorization to
the application, which sends its headers with :attr:`~Pyjo_MCP_Client.headers`.

See also
--------

:mod:`Pyjo.MCP.Server`, :mod:`Pyjo.MCP.Tool`, :mod:`Pyjo.UserAgent`,
:mod:`Pyjo.MCP`.

Classes
-------
"""

import Pyjo.EventEmitter
import Pyjo.Exception
import Pyjo.IOLoop
import Pyjo.IOLoop.ChildProcess
import Pyjo.IOLoop.Messages
import Pyjo.JSON
import Pyjo.JSON.RPC
import Pyjo.Promise
import Pyjo.SSE
import Pyjo.Transaction.HTTP
import Pyjo.UserAgent
import Pyjo.Util

# The package of the distribution, imported relatively, as pyright takes the regular package Pyjo of Pyjoyment, which
# hides the namespace that extend_path keeps open
from .. import MCP
from . import Tool

import builtins
import os
import re
import signal
import sys
import weakref

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Self, cast


type Anything = builtins.object

# The members of params that the header Mcp-Name has, for each method
_NAMES = {'tools/call': 'name', 'resources/read': 'uri', 'prompts/get': 'name'}

# A value of a header that is plain, without the spaces at its ends that HTTP drops, and one that looks encoded
_BASE64 = re.compile(r'=\?base64\?.*\?=', re.S)
_PLAIN = re.compile(r'[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?')


class Pyjo_MCP_Client(Pyjo.EventEmitter.object):
    """
    :mod:`Pyjo.MCP.Client` inherits all events and methods from
    :mod:`Pyjo.EventEmitter` and implements the following new ones.

    Events
    ------

    ``invalid_tool`` ::

        @client.on('invalid_tool')
        def invalid_tool(client, definition, e):
            ...

    Emitted for a tool of ``tools/list`` with an ``x-mcp-header`` that the
    specification does not allow, which :meth:`list_tools` leaves out, with the
    definition of the tool and the :mod:`Pyjo.Exception` of
    :mod:`Pyjo.MCP.Tool`. ::

        client.on('invalid_tool', lambda client, definition, e: print(f'{definition["name"]}: {e.message}'))

    ``notification`` ::

        @client.on('notification')
        def notification(client, message):
            ...

    Emitted for every message of the stream of events of a response that is
    not the response itself, as a notification of the progress of a tool, or,
    over the transport stdio, for every notification of the server that is not
    a message of a subscription of :meth:`listen`. ::

        client.on('notification', lambda client, message: print(message['method']))

    ``stderr`` ::

        @client.on('stderr')
        def stderr(client, chunk):
            ...

    Emitted for the standard error of the server of the transport stdio, as
    :class:`bytes`, which goes to the standard error of this process without
    a subscriber. The specification lets a server log there, so it is not an
    error of the server. ::

        client.on('stderr', lambda client, chunk: log.debug(chunk.decode(errors='replace')))
    """

    def __init__(
        self,
        url: str = 'http://localhost:3000/mcp',
        ua: Pyjo.UserAgent.object | None = None,
        name: str = 'Pyjo.MCP',
        version: str = '1.0.0',
        *,
        command: Sequence[str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        """::

            client = Pyjo.MCP.Client.new()
            client = Pyjo.MCP.Client.new('http://127.0.0.1:3000/mcp', name='calculator-client', version='2.0.0')
            client = Pyjo.MCP.Client.new('/mcp', ua=t.ua)
            client = Pyjo.MCP.Client.new(command=['uv', 'run', 'app.py', 'stdio'], cwd='/srv/app', env={'DEBUG': '1'})

        Construct a new :mod:`Pyjo.MCP.Client` object, of Streamable HTTP, or
        of the transport stdio with a ``command``.
        """
        super().__init__()

        self.command: list[str] | None = list(command) if command is not None else None
        """::

            command = client.command
            client.command = ['uv', 'run', 'app.py', 'stdio']

        The program and the arguments of the server of the transport stdio,
        which the client runs in a child process at its first request, and
        again at the first request after the process has exited, or ``None``
        for Streamable HTTP of :attr:`url`, the default.
        """

        self.cwd = cwd
        """::

            cwd = client.cwd
            client.cwd = '/srv/app'

        The working directory of the server of :attr:`command`, the one of this
        process by default.
        """

        self.env: dict[str, str] = dict(env or {})
        """::

            env = client.env
            client.env = {'DEBUG': '1'}

        The variables of the environment of the server of :attr:`command`,
        over the ones of this process, an empty :class:`dict` by default.
        """

        self.shutdown_timeout: float = 5
        """::

            timeout = client.shutdown_timeout
            client.shutdown_timeout = 1

        How long :meth:`close` waits for the server of :attr:`command` to exit
        after the end of its standard input, and then after ``SIGTERM``,
        before ``SIGKILL``, in seconds, ``5`` by default.
        """

        self.capabilities: dict[str, Any] = {}
        """::

            capabilities = client.capabilities
            client.capabilities = {'elicitation': {}}

        The capabilities that every request declares, an empty :class:`dict`
        by default.
        """

        self.headers: dict[str, Any] = {}
        """::

            headers = client.headers
            client.headers = {'Authorization': 'Bearer abc123'}

        The headers of HTTP of every request, as the ``Authorization`` of a
        server that requires a bearer token, an empty :class:`dict` by default.
        """

        self.name = name
        """::

            name = client.name
            client.name = 'calculator-client'

        The name of the client, ``Pyjo.MCP`` by default.
        """

        self.protocol_version = MCP.PROTOCOL_VERSION
        """::

            version = client.protocol_version
            client.protocol_version = '2026-07-28'

        The revision of the specification of the requests,
        :data:`Pyjo.MCP.PROTOCOL_VERSION` by default. A server that rejects it
        with the error ``-32022`` gets the request once more, of the newest
        revision that both support, which the client keeps for the next
        requests.
        """

        self.tools: dict[str, Tool.object] = {}
        """::

            tools = client.tools

        The :mod:`Pyjo.MCP.Tool` objects of the tools of the last
        :meth:`list_tools`, by their names, whose ``x-mcp-header`` give the
        headers ``Mcp-Param-{name}`` of their calls.
        """

        self.url = url
        """::

            url = client.url
            client.url = 'http://127.0.0.1:3000/mcp'

        The URL of the endpoint of MCP, ``http://localhost:3000/mcp`` by
        default.
        """

        self.version = version
        """::

            version = client.version
            client.version = '2.0.0'

        The version of the client, ``1.0.0`` by default.
        """

        self._id = 0
        self._ua = ua
        self._own_ua = False
        # The response of a stream of events, which the parser of the content takes from the body
        self._responses: weakref.WeakKeyDictionary[Pyjo.Transaction.HTTP.object, dict[str, Any]] = (
            weakref.WeakKeyDictionary()
        )

        # The server of the transport stdio, the requests that wait for their responses, and the subscriptions
        self._process: Pyjo.IOLoop.ChildProcess.object | None = None
        self._messages: Pyjo.IOLoop.Messages.object | None = None
        self._pending: dict[Any, Pyjo.Promise.object] = {}
        self._requests: dict[Any, dict[str, Any]] = {}
        self._listeners: dict[Any, Callable[[dict[str, Any]], Any]] = {}

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close_p()

    @property
    def process(self) -> Pyjo.IOLoop.ChildProcess.object | None:
        """::

            process = client.process

        The :mod:`Pyjo.IOLoop.ChildProcess` of the server of :attr:`command`
        while it runs, or ``None``. ::

            print(client.process.pid)
        """
        return self._process

    @property
    def ua(self) -> Pyjo.UserAgent.object:
        """::

            ua = client.ua
            client.ua = Pyjo.UserAgent.new()

        The :mod:`Pyjo.UserAgent` of the requests, a new one by default.
        """
        if self._ua is None:
            self._ua = Pyjo.UserAgent.new()
            self._own_ua = True
        return self._ua

    @ua.setter
    def ua(self, value: Pyjo.UserAgent.object) -> None:
        self._ua = value
        self._own_ua = False

    def build_notification(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """::

            notification = client.build_notification('notifications/cancelled', {'requestId': 1})

        Build a notification of JSON-RPC with the method and its parameters.
        """
        return {'jsonrpc': '2.0', 'method': method, 'params': params or {}}

    def build_request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """::

            request = client.build_request('tools/call', {'name': 'add', 'arguments': {'a': 1, 'b': 2}})

        Build a request of JSON-RPC with the method and its parameters, the
        next ``id`` of the client, and the ``_meta`` that every request
        carries, over the ``_meta`` of the parameters.
        """
        params = params or {}
        meta = {
            **cast(dict[str, Any], params.get('_meta') or {}),
            MCP.META_CLIENT_CAPABILITIES: self.capabilities,
            MCP.META_CLIENT_INFO: {'name': self.name, 'version': self.version},
            MCP.META_PROTOCOL_VERSION: self.protocol_version,
        }
        self._id += 1
        return {**self.build_notification(method, {**params, '_meta': meta}), 'id': self._id}

    def build_tx(self, request: dict[str, Any]) -> Pyjo.Transaction.HTTP.object:
        """::

            tx = client.build_tx(request)

        Build the :mod:`Pyjo.Transaction.HTTP` of a request or a notification,
        a POST to :attr:`url` with the headers of MCP made from the body, which
        reads a response in a stream of events too, as :meth:`send_request`
        does, so that a test sends what the client sends. ::

            # The request without its header Mcp-Name
            tx = client.build_tx(client.build_request('tools/call', {'name': 'add', 'arguments': {}}))
            tx.req.headers.remove('Mcp-Name')
            t.request_ok(tx).status_is(400)
        """
        tx = self.ua.build_tx('POST', self.url, self._headers(request), json=request)
        id = request.get('id')

        def sse(content: Any, event: Any = None) -> None:
            if event and (message := _message(event)) is not None:
                if _is_response(message, id):
                    self._responses[tx] = message
                else:
                    self.emit('notification', message)

        tx.res.content.on('sse', sse)
        return tx

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        /,
        *,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> dict[str, Any]:
        """::

            result = client.call_tool('greet')
            result = client.call_tool('greet', {'name': 'Pyjo'})
            result = client.call_tool('delete', {'path': 'a.txt'}, input_responses=responses, request_state=state)

        Call a tool with its arguments and return its result, or raise the
        :class:`Pyjo.JSON.RPC.Error` of the response. A result with
        ``isError`` is a result, of an error of the execution of the tool. ::

            result = client.call_tool('divide', {'a': 1, 'b': 0})
            if result['isError']:
                print(result['content'][0]['text'])

        A result whose ``resultType`` is ``input_required`` asks for input
        first, with the requests of its ``inputRequests``, which the client
        answers, and the same call again with the responses, by the keys of
        the requests, as ``input_responses``, and the ``requestState`` of the
        result as ``request_state``, is the next round of the request. ::

            result = client.call_tool('delete', {'path': 'a.txt'})
            while result['resultType'] == 'input_required':
                responses = {key: {'action': 'accept'} for key in result['inputRequests']}
                state = result.get('requestState')
                result = client.call_tool('delete', {'path': 'a.txt'}, input_responses=responses, request_state=state)
        """
        return _result(self.send_request(self._call_tool(name, arguments, input_responses, request_state)))

    def call_tool_p(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        /,
        *,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> Pyjo.Promise.object:
        """::

            promise = client.call_tool_p('greet', {'name': 'Pyjo'})

        Same as :meth:`call_tool`, but returns a :mod:`Pyjo.Promise` of the
        result instead of blocking.
        """
        return _then(self.send_request_p(self._call_tool(name, arguments, input_responses, request_state)), _result)

    def close(self) -> None:
        """::

            client.close()

        End the server of :attr:`command`, as the specification asks of a
        client of the transport stdio: close its standard input, wait
        :attr:`shutdown_timeout` seconds for it to exit, then send ``SIGTERM``,
        and ``SIGKILL`` after as long again, and block until it has exited.
        The requests in progress fail. A client of Streamable HTTP closes the
        connections of its :attr:`ua`, unless the user agent was given to it.
        A ``with`` block closes the client at its end. ::

            with Pyjo.MCP.Client.new(command=['python', 'calculator.py', 'stdio']) as client:
                print(client.list_tools()['tools'])
        """
        if self._process is None:
            self.close_p()
            return
        _wait(self.close_p())

    def close_p(self) -> Pyjo.Promise.object:
        """::

            promise = client.close_p()

        Same as :meth:`close`, but returns a :mod:`Pyjo.Promise` that is
        fulfilled once the server has exited, instead of blocking. An
        ``async with`` block closes the client with it. ::

            async with Pyjo.MCP.Client.new(command=['python', 'calculator.py', 'stdio']) as client:
                print((await client.list_tools_p())['tools'])
        """
        if self._own_ua and self._ua is not None:
            self._ua.close()
        if (process := self._process) is None or (messages := self._messages) is None:
            return Pyjo.Promise.resolve()
        loop = Pyjo.IOLoop.singleton
        timers: list[str] = []

        def kill(loop: Any) -> None:
            process.kill(signal.SIGKILL)

        def terminate(loop: Any) -> None:
            process.kill(signal.SIGTERM)
            timers.append(loop.timer(self.shutdown_timeout, kill))

        def closed(*args: Any) -> None:
            for timer in timers:
                loop.remove(timer)

        promise = process.once_p('close').then(closed)
        timers.append(loop.timer(self.shutdown_timeout, terminate))
        messages.close_gracefully()
        return promise

    def complete(
        self, ref: dict[str, Any], argument: str, value: str, arguments: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """::

            result = client.complete({'type': 'ref/prompt', 'name': 'review'}, 'language', 'Py')
            result = client.complete({'type': 'ref/resource', 'uri': 'repo://{owner}/{repo}'}, 'repo', 'Py', {'owner': 'dex4er'})

        Complete the value of an argument of a prompt, or of a variable of a
        resource template, with ``completion/complete``, with the values of the
        other arguments, and return its result, or raise the
        :class:`Pyjo.JSON.RPC.Error` of the response. ::

            print(client.complete({'type': 'ref/prompt', 'name': 'review'}, 'language', 'P')['completion']['values'])
        """
        return _result(self.send_request(self._complete(ref, argument, value, arguments)))

    def complete_p(
        self, ref: dict[str, Any], argument: str, value: str, arguments: dict[str, str] | None = None
    ) -> Pyjo.Promise.object:
        """::

            promise = client.complete_p({'type': 'ref/prompt', 'name': 'review'}, 'language', 'Py')

        Same as :meth:`complete`, but returns a :mod:`Pyjo.Promise` of the
        result instead of blocking.
        """
        return _then(self.send_request_p(self._complete(ref, argument, value, arguments)), _result)

    def discover(self) -> dict[str, Any]:
        """::

            result = client.discover()

        Discover the revisions, the capabilities and the instructions of the
        server with ``server/discover``.
        """
        return _result(self.send_request(self.build_request('server/discover')))

    def discover_p(self) -> Pyjo.Promise.object:
        """::

            promise = client.discover_p()

        Same as :meth:`discover`, but returns a :mod:`Pyjo.Promise` of the
        result instead of blocking.
        """
        return _then(self.send_request_p(self.build_request('server/discover')), _result)

    def get_prompt(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        /,
        *,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> dict[str, Any]:
        """::

            result = client.get_prompt('summary')
            result = client.get_prompt('review', {'code': 'x = 1'})
            result = client.get_prompt('review', {'code': 'x = 1'}, input_responses=responses, request_state=state)

        Get the messages of a prompt with its arguments, whose values are
        strings, and return its result, or raise the
        :class:`Pyjo.JSON.RPC.Error` of the response, with the input of the
        rounds of a request as :meth:`call_tool` has it. ::

            for message in client.get_prompt('review', {'code': 'x = 1'})['messages']:
                print(message['role'], message['content'].get('text'))
        """
        return _result(self.send_request(self._get_prompt(name, arguments, input_responses, request_state)))

    def get_prompt_p(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        /,
        *,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> Pyjo.Promise.object:
        """::

            promise = client.get_prompt_p('review', {'code': 'x = 1'})

        Same as :meth:`get_prompt`, but returns a :mod:`Pyjo.Promise` of the
        result instead of blocking.
        """
        return _then(self.send_request_p(self._get_prompt(name, arguments, input_responses, request_state)), _result)

    def list_prompts(self) -> dict[str, Any]:
        """::

            result = client.list_prompts()

        List the prompts of the server with ``prompts/list``. ::

            for prompt in client.list_prompts()['prompts']:
                print(prompt['name'], [argument['name'] for argument in prompt.get('arguments', [])])
        """
        return _result(self.send_request(self.build_request('prompts/list')))

    def list_prompts_p(self) -> Pyjo.Promise.object:
        """::

            promise = client.list_prompts_p()

        Same as :meth:`list_prompts`, but returns a :mod:`Pyjo.Promise` of the
        result instead of blocking.
        """
        return _then(self.send_request_p(self.build_request('prompts/list')), _result)

    def list_resources(self) -> dict[str, Any]:
        """::

            result = client.list_resources()

        List the resources of the server with ``resources/list``. ::

            for resource in client.list_resources()['resources']:
                print(resource['uri'], resource.get('mimeType'))
        """
        return _result(self.send_request(self.build_request('resources/list')))

    def list_resources_p(self) -> Pyjo.Promise.object:
        """::

            promise = client.list_resources_p()

        Same as :meth:`list_resources`, but returns a :mod:`Pyjo.Promise` of
        the result instead of blocking.
        """
        return _then(self.send_request_p(self.build_request('resources/list')), _result)

    def list_resource_templates(self) -> dict[str, Any]:
        """::

            result = client.list_resource_templates()

        List the resource templates of the server with
        ``resources/templates/list``, whose URIs :meth:`read_resource` reads. ::

            for template in client.list_resource_templates()['resourceTemplates']:
                print(template['uriTemplate'], template.get('mimeType'))
        """
        return _result(self.send_request(self.build_request('resources/templates/list')))

    def list_resource_templates_p(self) -> Pyjo.Promise.object:
        """::

            promise = client.list_resource_templates_p()

        Same as :meth:`list_resource_templates`, but returns a
        :mod:`Pyjo.Promise` of the result instead of blocking.
        """
        return _then(self.send_request_p(self.build_request('resources/templates/list')), _result)

    def list_tools(self) -> dict[str, Any]:
        """::

            result = client.list_tools()

        List the tools of the server with ``tools/list``, and keep them in
        :attr:`tools`, which the calls take the headers of their arguments
        from. A tool whose ``x-mcp-header`` the specification does not allow
        is left out of the result and of :attr:`tools`, as the specification
        requires, with the event ``invalid_tool``. ::

            for tool in client.list_tools()['tools']:
                print(tool['name'], tool.get('description'))
        """
        return _result(self.send_request(self.build_request('tools/list')))

    def list_tools_p(self) -> Pyjo.Promise.object:
        """::

            promise = client.list_tools_p()

        Same as :meth:`list_tools`, but returns a :mod:`Pyjo.Promise` of the
        result instead of blocking.
        """
        return _then(self.send_request_p(self.build_request('tools/list')), _result)

    def listen(self, notifications: dict[str, Any], cb: Callable[[dict[str, Any]], Any]) -> dict[str, Any] | None:
        """::

            result = client.listen({'toolsListChanged': True}, lambda message: print(message['method']))
            result = client.listen({'resourceSubscriptions': ['file:///project/README.md']}, cb)

        Open a subscription with ``subscriptions/listen``, for the
        notifications that the filter asks for, ``toolsListChanged``,
        ``promptsListChanged``, ``resourcesListChanged`` and
        ``resourceSubscriptions``, and block until it ends. The function gets
        every message of the subscription, starting with
        ``notifications/subscriptions/acknowledged``, whose ``notifications``
        are the ones that the server sends, and closes the subscription when it
        returns ``False``. Return the result of the response with which the
        server ends the subscription, or ``None`` for one that the function
        closed, or raise the :class:`Pyjo.JSON.RPC.Error` of the response, or
        a :mod:`Pyjo.Exception` for a connection that closes without one. ::

            # Until the third change of the resource
            def updated(message):
                if message['method'] == 'notifications/resources/updated':
                    updated.count += 1
                    print(f'Changed: {message["params"]["uri"]}')
                return updated.count < 3

            updated.count = 0
            client.listen({'resourceSubscriptions': ['file:///project/README.md']}, updated)
            print(client.read_resource('file:///project/README.md')['contents'][0]['text'])

        Over the transport stdio, the messages of the subscription are those of
        the ``subscriptionId`` of its request, and the function closes it with
        ``notifications/cancelled``.
        """
        if self.command is not None:
            return _wait(self.listen_p(notifications, cb))
        tx, finished = self._listen(notifications, cb)
        return finished(self.ua.start(tx))

    def listen_p(self, notifications: dict[str, Any], cb: Callable[[dict[str, Any]], Any]) -> Pyjo.Promise.object:
        """::

            promise = client.listen_p({'toolsListChanged': True}, lambda message: print(message['method']))

        Same as :meth:`listen`, but returns a :mod:`Pyjo.Promise` of the
        result instead of blocking.
        """
        if self.command is not None:
            return self._listen_stdio_p(notifications, cb)
        tx, finished = self._listen(notifications, cb)

        def failed(e: Any) -> Any:
            return finished(tx)

        return self.ua.start_p(tx).then(finished, failed)

    def read_resource(
        self, uri: str, *, input_responses: dict[str, Any] | None = None, request_state: str | None = None
    ) -> dict[str, Any]:
        """::

            result = client.read_resource('file:///project/README.md')
            result = client.read_resource('file:///project/README.md', input_responses=responses, request_state=state)

        Read the contents of a resource with ``resources/read`` and return its
        result, or raise the :class:`Pyjo.JSON.RPC.Error` of the response, as
        the one of a resource that does not exist, with the input of the
        rounds of a request as :meth:`call_tool` has it. ::

            for contents in client.read_resource('file:///project/README.md')['contents']:
                print(contents.get('text'))
        """
        return _result(self.send_request(self._read_resource(uri, input_responses, request_state)))

    def read_resource_p(
        self, uri: str, *, input_responses: dict[str, Any] | None = None, request_state: str | None = None
    ) -> Pyjo.Promise.object:
        """::

            promise = client.read_resource_p('file:///project/README.md')

        Same as :meth:`read_resource`, but returns a :mod:`Pyjo.Promise` of
        the result instead of blocking.
        """
        return _then(self.send_request_p(self._read_resource(uri, input_responses, request_state)), _result)

    def read_response(self, tx: Pyjo.Transaction.HTTP.object, request: dict[str, Any]) -> dict[str, Any] | None:
        """::

            response = client.read_response(tx, request)

        Read the response of a request from its transaction of
        :meth:`build_tx`, once the transaction is done, as
        :meth:`send_request` does: from JSON or from a stream of events, and
        with the tools of a result of ``tools/list`` kept in :attr:`tools`,
        without the ones of the event ``invalid_tool``. ::

            request = client.build_request('tools/list')
            tx = client.ua.start(client.build_tx(request))
            print(client.read_response(tx, request)['result']['tools'])
        """
        return self._response(request, self._read_response(tx, request))

    def send_request(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """::

            response = client.send_request(request)

        Send a request or a notification and return the response, or ``None``
        for a notification, which the server accepts without a response, ``202
        Accepted`` over Streamable HTTP. A response of HTTP without one of
        JSON-RPC fails with a :mod:`Pyjo.Exception`, with the text of an error
        in plain text, as a server of an older revision tells the revisions
        that it supports, and so does a server of :attr:`command` that cannot
        run or exits before the response. ::

            response = client.send_request(client.build_request('tools/list'))
            print(response['result']['tools'])

        The blocking methods cannot be called in an event loop that runs
        already, where the methods with a promise can: over the transport
        stdio, they wait for their responses with the event loop, and over
        Streamable HTTP, a blocking request of the user agent fails there on a
        reactor whose event loops do not nest, as :mod:`Pyjo.Reactor.Asyncio`,
        the default one.
        """
        if self.command is not None:
            return _wait(self.send_request_p(request))
        response = self.read_response(self.ua.start(self.build_tx(request)), request)
        if self._renegotiate(request, response):
            response = self.read_response(self.ua.start(self.build_tx(request)), request)
        return response

    def send_request_p(self, request: dict[str, Any]) -> Pyjo.Promise.object:
        """::

            promise = client.send_request_p(request)

        Same as :meth:`send_request`, but returns a :mod:`Pyjo.Promise` of the
        response instead of blocking. The promise of this method, and the ones
        of the other methods with ``_p`` but :meth:`listen_p`, abandon the
        request when they are cancelled with
        :meth:`~Pyjo.Promise.Pyjo_Promise.cancel`, as when the coroutine that
        awaits them is cancelled: the connection of Streamable HTTP closes, and
        the transport stdio sends ``notifications/cancelled``, as the
        specification has it, and drops a response that comes after it. The
        promise is rejected with ``Request cancelled``. ::

            promise = client.call_tool_p('count', {'to': 100})
            Pyjo.IOLoop.timer(1, lambda loop: promise.cancel())
        """
        current: list[Pyjo.Promise.object] = []

        def start() -> Pyjo.Promise.object:
            current[:] = [self._send_p(request)]
            return current[0]

        def renegotiate(response: Any = None) -> Any:
            return start() if self._renegotiate(request, response) else response

        def cancel() -> None:
            for promise in current:
                promise.cancel()

        return _cancellable(start().then(renegotiate), cancel)

    def _call_tool(
        self, name: str, arguments: dict[str, Any] | None, responses: dict[str, Any] | None, state: str | None
    ) -> dict[str, Any]:
        return self.build_request('tools/call', _input({'name': name, 'arguments': arguments or {}}, responses, state))

    def _complete(
        self, ref: dict[str, Any], argument: str, value: str, arguments: dict[str, str] | None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {'ref': ref, 'argument': {'name': argument, 'value': value}}
        if arguments is not None:
            params['context'] = {'arguments': arguments}
        return self.build_request('completion/complete', params)

    def _get_prompt(
        self, name: str, arguments: dict[str, Any] | None, responses: dict[str, Any] | None, state: str | None
    ) -> dict[str, Any]:
        return self.build_request('prompts/get', _input({'name': name, 'arguments': arguments or {}}, responses, state))

    def _headers(self, request: dict[str, Any]) -> dict[str, Any]:
        # The headers of MCP, which mirror the body, as the server checks them
        method = request.get('method')
        params = _object(request.get('params'))
        meta = _object(params.get('_meta'))
        headers = {
            **self.headers,
            'Accept': 'application/json, text/event-stream',
            'MCP-Protocol-Version': meta.get(MCP.META_PROTOCOL_VERSION, self.protocol_version),
            'Mcp-Method': method,
        }
        if isinstance(method, str) and (key := _NAMES.get(method)) is not None:
            headers['Mcp-Name'] = _encode(params.get(key, ''))
        if method == 'tools/call' and (tool := self.tools.get(params.get('name', ''))) is not None:
            for name, path, _ in tool.header_params:
                if (value := _value(params.get('arguments'), path)) is not None:
                    headers[f'Mcp-Param-{name}'] = _encode(value)
        return headers

    def _listen(
        self, notifications: dict[str, Any], cb: Callable[[dict[str, Any]], Any]
    ) -> tuple[Pyjo.Transaction.HTTP.object, Callable[..., dict[str, Any] | None]]:
        # The transaction of a subscription, and the result of the transaction when it is done
        request = self.build_request('subscriptions/listen', {'notifications': notifications})
        tx = self.build_tx(request)
        closed = False

        # The messages of the subscription, which the function closes, but its response
        def sse(content: Any, event: Any = None) -> None:
            nonlocal closed
            if closed or not event or (message := _message(event)) is None or _is_response(message, request['id']):
                return
            if cb(message) is False:
                closed = True
                tx.res.error = {'message': 'Interrupted'}

        tx.res.content.on('sse', sse)

        def finished(tx: Pyjo.Transaction.HTTP.object) -> dict[str, Any] | None:
            return None if closed else _result(self.read_response(tx, request))

        return tx, finished

    def _read_resource(self, uri: str, responses: dict[str, Any] | None, state: str | None) -> dict[str, Any]:
        return self.build_request('resources/read', _input({'uri': uri}, responses, state))

    def _renegotiate(self, request: dict[str, Any], response: Any) -> bool:
        # The newest revision that both support, for one more request, after the error of an unsupported one
        error = _object(_object(response).get('error'))
        if error.get('code') != MCP.UNSUPPORTED_PROTOCOL_VERSION:
            return False
        supported = _object(error.get('data')).get('supported')
        supported = cast(list[Any], supported) if isinstance(supported, list) else []
        version = next((version for version in MCP.SUPPORTED_VERSIONS if version in supported), None)
        if version is None or version == self.protocol_version:
            return False
        self.protocol_version = version
        _object(_object(request.get('params')).get('_meta'))[MCP.META_PROTOCOL_VERSION] = version
        return True

    def _read_response(self, tx: Pyjo.Transaction.HTTP.object, request: dict[str, Any]) -> dict[str, Any] | None:
        # The response of a stream of events, which the parser of the content takes from the body
        res = tx.res
        if (response := self._responses.pop(tx, None)) is not None:
            return response
        if res.code == 202:
            return None

        # The events that stay in the body of a stream whose Content-Type has parameters, which the parser of the content
        # does not parse
        if (res.headers.content_type or '').startswith('text/event-stream'):
            buffer = bytearray(res.body)
            while (event := Pyjo.SSE.parse_event(buffer)) is not None:
                if (message := _message(event)) is None:
                    continue
                if _is_response(message, request.get('id')):
                    return message
                self.emit('notification', message)

        if isinstance(response := res.json(), dict):
            return cast(dict[str, Any], response)

        # The text of the error, as a server of an older revision of MCP tells the revisions it supports in plain text
        error = tx.error or {}
        message = f'{self.url}: {error.get("code") or ""} {error.get("message", "No response")}'.strip()
        if (res.headers.content_type or '').startswith('text/plain') and (body := res.text.strip()):
            message += f': {body}'
        raise Pyjo.Exception.new(message)

    def _listen_stdio_p(
        self, notifications: dict[str, Any], cb: Callable[[dict[str, Any]], Any]
    ) -> Pyjo.Promise.object:
        # A subscription of the transport stdio, whose messages are those of its subscriptionId, and which the function
        # closes with notifications/cancelled, without a response
        request = self.build_request('subscriptions/listen', {'notifications': notifications})
        id = request['id']
        closed = False

        def message(message: dict[str, Any]) -> None:
            nonlocal closed
            if not closed and cb(message) is False:
                closed = True
                promise.cancel()

        def done(response: Any = None) -> dict[str, Any]:
            self._listeners.pop(id, None)
            return _result(response)

        def failed(e: Any = None) -> Any:
            self._listeners.pop(id, None)
            return None if closed else Pyjo.Promise.reject(e)

        self._listeners[id] = message
        promise = self._send_p(request)
        return promise.then(done, failed)

    def _receive(self, data: bytes) -> None:
        # A message of the server of the transport stdio: the response of a request, a message of a subscription, or
        # another notification
        try:
            message = Pyjo.JSON.decode_json(data)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        message = cast(dict[str, Any], message)
        if 'method' not in message:
            if (promise := self._pending.pop(message.get('id'), None)) is not None:
                promise.resolve(self._response(self._requests.pop(message.get('id'), {}), message))
            return
        meta = _object(_object(message.get('params')).get('_meta'))
        if (listener := self._listeners.get(meta.get(MCP.META_SUBSCRIPTION_ID))) is not None:
            listener(message)
            return
        self.emit('notification', message)

    def _response(self, request: dict[str, Any], response: Any) -> Any:
        # The response with the tools of a result of tools/list kept, without the ones of the event invalid_tool
        if request.get('method') == 'tools/list' and isinstance(result := _object(response).get('result'), dict):
            response = {**_object(response), 'result': self._tools(cast(dict[str, Any], result))}
        return response

    def _send_p(self, request: dict[str, Any]) -> Pyjo.Promise.object:
        # One request of the transport, whose promise abandons it when it is cancelled
        if self.command is None:
            started = self.ua.start_p(self.build_tx(request))

            def response(tx: Pyjo.Transaction.HTTP.object) -> dict[str, Any] | None:
                return self.read_response(tx, request)

            return _cancellable(started.then(response), started.cancel)

        messages = self._spawn()
        if (id := request.get('id')) is None:
            if messages is not None:
                messages.send(Pyjo.JSON.encode_json(request))
            return Pyjo.Promise.resolve(None)

        def cancel() -> None:
            if self._pending.pop(id, None) is None:
                return
            self._requests.pop(id, None)
            self._listeners.pop(id, None)
            if messages is not None and self._messages is messages:
                notification = self.build_notification('notifications/cancelled', {'requestId': id})
                messages.send(Pyjo.JSON.encode_json(notification))
            promise.reject(Pyjo.Exception.new('Request cancelled'))

        promise = Pyjo.Promise.new(cancel=cancel)
        self._pending[id] = promise
        self._requests[id] = request
        if messages is not None:
            messages.send(Pyjo.JSON.encode_json(request))
        return promise

    def _spawn(self) -> Pyjo.IOLoop.Messages.object | None:
        # The server of the transport stdio, which runs from the first request until it exits, or None for a program
        # that cannot run, whose event error fails the requests
        if self._process is not None:
            return self._messages
        command = self.command or []
        name = ' '.join(command)
        process = Pyjo.IOLoop.ChildProcess.new()
        ref = weakref.ref(self)

        # The requests in progress fail once the server is gone, and the next request runs it again
        def ended(message: str) -> None:
            if (client := ref()) is None or client._process is not process:
                return
            client._process = client._messages = None
            pending, client._pending, client._requests, client._listeners = client._pending, {}, {}, {}
            for promise in pending.values():
                promise.reject(Pyjo.Exception.new(f'{name}: {message}'))

        def error(process: Any, e: BaseException) -> None:
            ended(str(e))

        def close(process: Any, code: int | None, signal_: int | None) -> None:
            ended(f'Exited with signal {signal_}' if signal_ is not None else f'Exited with code {code}')

        def stderr(stream: Any, chunk: bytes) -> None:
            if (client := ref()) is not None and client.has_subscribers('stderr'):
                client.emit('stderr', chunk)
            elif (buffer := getattr(sys.stderr, 'buffer', None)) is not None:
                buffer.write(chunk)
                buffer.flush()
            else:
                sys.stderr.write(chunk.decode(errors='replace'))

        def receive(messages: Any, data: bytes) -> None:
            if (client := ref()) is not None:
                client._receive(data)

        process.on('error', error)
        process.on('close', close)
        process.spawn(command, cwd=self.cwd, env={**os.environ, **self.env} if self.env else None)
        self._process = process
        if process.stdout is None or process.stdin is None or process.stderr is None:
            return None
        process.stderr.on('read', stderr)
        self._messages = messages = Pyjo.IOLoop.Messages.new(process.stdout, output=process.stdin)
        messages.on('message', receive)
        return messages

    def _tools(self, result: dict[str, Any]) -> dict[str, Any]:
        # The tools whose x-mcp-header the specification allows, as a client excludes the others
        def nothing(**arguments: Any) -> None:
            return None

        tools: dict[str, Tool.object] = {}
        definitions: list[Any] = []
        for definition in cast(list[Any], result.get('tools') or []):
            definition_ = _object(definition)
            try:
                tool = Tool.new(
                    nothing,
                    name=definition_.get('name'),
                    input_schema=definition_.get('inputSchema') or {'type': 'object'},
                )
            except Pyjo.Exception.object as e:
                self.emit('invalid_tool', definition, e)
                continue
            tools[tool.name] = tool
            definitions.append(definition)
        self.tools = tools
        return {**result, 'tools': definitions}


def _cancellable(promise: Pyjo.Promise.object, cancel: Callable[[], Any]) -> Pyjo.Promise.object:
    # A promise of the value of another one, which cancels what the other one waits for, as a promise of then does not
    cancellable = Pyjo.Promise.new(cancel=cancel)

    # Without returning the promise that they settle, which the promise of then would follow and leave unhandled
    def resolve(*values: Any) -> None:
        cancellable.resolve(*values)

    def reject(*reasons: Any) -> None:
        cancellable.reject(*reasons)

    promise.then(resolve, reject)
    return cancellable


def _encode(value: Any) -> str:
    # A value of a header, plain ASCII, or Base64 of UTF-8 with the sentinel of MCP
    text = value if isinstance(value, str) else Pyjo.JSON.to_json(value)
    if _PLAIN.fullmatch(text) and not _BASE64.fullmatch(text):
        return text
    return f'=?base64?{Pyjo.Util.b64_encode(text.encode(), "")}?='


def _input(params: dict[str, Any], responses: dict[str, Any] | None, state: str | None) -> dict[str, Any]:
    # The parameters of a request with the input of the rounds before
    if responses is not None:
        params['inputResponses'] = responses
    if state is not None:
        params['requestState'] = state
    return params


def _is_response(message: dict[str, Any], id: Any) -> bool:
    return id is not None and message.get('id') == id and 'method' not in message


def _message(event: Any) -> dict[str, Any] | None:
    # The message of JSON-RPC of an event, or None
    try:
        message = Pyjo.JSON.decode_json(_object(event).get('text') or '')
    except ValueError:
        return None
    return cast(dict[str, Any], message) if isinstance(message, dict) else None


def _object(value: Anything) -> dict[str, Any]:
    # An object of JSON, or an empty one for another value
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _result(response: Any) -> dict[str, Any]:
    # The result of a response, or the error of JSON-RPC that it has
    if response is None:
        raise Pyjo.Exception.new('No response')
    if 'error' in (response_ := _object(response)):
        raise Pyjo.JSON.RPC.Error.from_json(response_['error'])
    return _object(response_.get('result'))


def _then(promise: Pyjo.Promise.object, cb: Callable[[Any], Any]) -> Pyjo.Promise.object:
    # The then of a promise that stays cancellable
    return _cancellable(promise.then(cb), promise.cancel)


def _value(arguments: Any, path: list[str]) -> Any:
    # The value of an argument at the path of its properties
    for key in path:
        if not isinstance(arguments, dict):
            return None
        arguments = cast(dict[str, Any], arguments).get(key)
    return arguments


def _wait(promise: Pyjo.Promise.object) -> Any:
    # The value of a promise for a blocking method, which waits for it with the event loop, or raises its error
    if promise.ioloop.is_running:
        raise Pyjo.Exception.new('A blocking method cannot run in an event loop that runs already, use the one with _p')
    results: list[Any] = []
    errors: list[Any] = []

    def done(value: Any = None) -> None:
        results.append(value)

    def failed(e: Any = None) -> None:
        errors.append(e)

    promise.then(done, failed).wait()
    if errors:
        e = errors[0]
        raise e if isinstance(e, BaseException) else Pyjo.Exception.new(str(e))
    return results[0] if results else None


new = Pyjo_MCP_Client.new
object = Pyjo_MCP_Client
Client = Pyjo_MCP_Client
