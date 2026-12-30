"""An ordinary test messaging adapter using a loopback network boundary."""
import hmac
from uuid import uuid4

from aiohttp import web
from gateway.config import Platform
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent


class OrdinaryDM(BasePlatformAdapter):
    def __init__(self, config):
        super().__init__(config, Platform('fixturechat'))
        self.outbox = []

    async def connect(self, *, is_reconnect=False):
        app = web.Application(client_max_size=4096)
        app.router.add_post('/message', self.inbound)
        app.router.add_get('/messages', self.outbound)
        self.listener = web.AppRunner(app, access_log=None)
        await self.listener.setup()
        await web.TCPSite(self.listener, '127.0.0.1', self.config.extra['port']).start()
        self._mark_connected()
        return True

    async def disconnect(self):
        await self.listener.cleanup()
        self._mark_disconnected()

    def authenticate(self, request):
        # The network peer stands in for a messaging service, not for Hermes authorization.
        if not hmac.compare_digest(request.headers.get('Authorization', ''), 'Bearer ' + self.config.token):
            raise web.HTTPUnauthorized()

    async def inbound(self, request):
        self.authenticate(request)
        body = await request.json()
        source = self.build_source(chat_id=body['chat'], chat_type=body.get('type', 'dm'), user_id=body['user'])
        await self.handle_message(MessageEvent(text=body['text'], source=source, message_id=uuid4().hex))
        return web.json_response({}, status=202)

    async def outbound(self, request):
        self.authenticate(request)
        return web.json_response(self.outbox, headers={'Cache-Control': 'no-store'})

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.outbox.append([chat_id, content])
        return SendResult(success=True, message_id=uuid4().hex)

    async def get_chat_info(self, chat_id):
        return {'id': chat_id, 'name': 'Fixture', 'type': 'dm'}


def register(ctx):
    ctx.register_platform('fixturechat', 'Fixture Chat', OrdinaryDM, lambda: True,
                          allowed_users_env='FIXTURECHAT_ALLOWED_USERS')
    # Contract probe only; never creates or reports a credential request.
    from gateway.platform_adapter import RouteResponse
    from gateway.session_context import bound_session_key

    def probe(request):
        return RouteResponse(body='no-native-turn' if not bound_session_key() else 'native-turn')

    ctx.register_sdk_http_route('POST', '/auth-probe', probe)
