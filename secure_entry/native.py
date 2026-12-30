"""Narrow native API adapter. Never resolves existing passwords or bypasses approval context."""
from pathlib import Path
from urllib.parse import urlsplit


def interrupt_module():
    """Select the native interruption state without relying on lazy aliases."""
    try:
        from tools import context as native_interrupt
    except ImportError:
        from tools import interrupt as native_interrupt
    return native_interrupt


class MissingSessionID(ValueError):
    pass


class MissingSessionBinding(ValueError):
    pass


LEGACY_DM = frozenset(('photon', 'discord', 'telegram'))


def ordinary_dm_source(bound):
    """Read the stock 1.1.1 gateway's current inbound event, never a supplied destination."""
    from hermes_cli.plugins_manifest import running_hermes_version
    if running_hermes_version() != '1.1.1':
        raise MissingSessionBinding('Ordinary DM binding unavailable on this Hermes version')
    from gateway.platforms.event import MessageEvent
    from gateway.session_context import _SESSION_TURN_EVENT, bound_session_env
    from agent.turn_facade import detached_fork_origin
    event = _SESSION_TURN_EVENT.get()
    source = getattr(event, 'source', None)
    actor = bound_session_env('HERMES_SESSION_ACTOR_ID')
    if (not isinstance(event, MessageEvent) or event.internal or event.inherit_channel_pin
            or detached_fork_origin() or event.turn_origin() is not None
            or event.voice_consult or getattr(source, 'is_bot', False)
            or (actor and actor != bound.user_id)
            or (getattr(getattr(source, 'platform', None), 'value', ''),
                getattr(source, 'chat_type', ''), str(getattr(source, 'chat_id', '')),
                str(getattr(source, 'user_id', ''))) !=
               (bound.platform, 'dm', bound.chat_id, bound.user_id)):
        raise MissingSessionBinding('No authenticated originating ordinary DM')
    return source


def deliver_ordinary_dm(bound, message):
    """Use the receiving adapter, with the original source; no mirror or cross-chat sender."""
    import asyncio
    from gateway.run import _gateway_runner_ref
    runner = _gateway_runner_ref()
    loop = getattr(runner, '_gateway_loop', None)
    if loop is None or not loop.is_running() or not getattr(runner, '_running', False):
        return False
    try:
        if asyncio.get_running_loop() is loop:
            return False  # This blocking entry point belongs to a tool worker.
    except RuntimeError:
        pass
    source = ordinary_dm_source(bound)

    async def send():
        if ordinary_dm_source(bound) is not source:
            return False
        adapter = runner._intake_adapter_for(source)
        if getattr(adapter, 'platform', None) is not source.platform:
            # A shared relay adapter has a different logical platform. Its generic send
            # can route by a mutable chat-ID cache, not by this exact incoming platform.
            return False
        metadata = {**(runner._thread_metadata_for_source(source) or {}), '_interim_send': True}
        result = await adapter.send_private_notice(bound.chat_id, bound.user_id, message, metadata=metadata)
        return getattr(result, 'success', False) is True

    coro = send()
    try:
        future = asyncio.run_coroutine_threadsafe(coro, loop)
    except RuntimeError:
        coro.close()
        return False
    try:
        return future.result(timeout=30)
    except Exception:
        future.cancel()  # Do not retry an uncertain send or report an exception carrying the URL.
        return False


def approval_wait_module():
    """Resolve the host's own wait ledger, never substitute a clock or consent."""
    try:
        import approval.human_wait as wait
    except ModuleNotFoundError as exc:
        if exc.name != 'approval':
            raise
        from tools import approval_human_wait as wait
    return wait


def validate_origin(origin):
    from agent.vault_store import normalize_origin
    parsed = urlsplit(origin)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in ('', '/')
            or normalize_origin(origin) != origin):
        raise ValueError('An exact HTTPS origin without path is required')
    return origin


# Keep the lifecycle key/session slots last; payment timing uses owner[-2].
# Named fields prevent routing a topic capability using a shifted tuple index.
from typing import NamedTuple


class Owner(NamedTuple):
    home: str
    platform: str
    chat_type: str
    chat_id: str
    user_id: str
    profile: str
    thread_id: str
    message_id: str
    task_id: str
    session_key: str
    session_id: str


def owner(expected_home, *, allow_telegram_topic=False, task_id=''):
    from hermes_constants import get_hermes_home
    from gateway.session_context import get_session_env
    from tools.approval_context import (_is_cron_approval_context, _is_single_query_approval_context,
                                        _is_unattended_platform_approval_context)
    from agent.delegation_context import is_delegated_child_context
    if (_is_cron_approval_context() or _is_single_query_approval_context()
            or _is_unattended_platform_approval_context() or is_delegated_child_context()):
        raise ValueError('Secure entry requires the originating human DM conversation')
    home = str(Path(get_hermes_home()).resolve())
    values = tuple(get_session_env('HERMES_SESSION_' + key, '') for key in
                   ('PLATFORM', 'CHAT_TYPE', 'CHAT_ID', 'USER_ID', 'KEY', 'ID'))
    topic = allow_telegram_topic and values[:2] == ('telegram', 'group')
    if (home != str(Path(expected_home).resolve()) or not values[0]
            or (values[1] != 'dm' and not topic)):
        raise ValueError('Secure entry requires a bound supported conversation and matching profile')
    if not values[-1]:
        raise MissingSessionID('Missing session ID binding')
    if not all(values[2:]):
        raise MissingSessionBinding('Missing session binding')
    # Native getters retain a legacy process-env fallback. Admission requires
    # authenticated task-local values, for metadata tools as well as callbacks.
    import contextvars
    local = {var.name: value for var, value in contextvars.copy_context().items()}
    for key, value in zip(('PLATFORM', 'CHAT_TYPE', 'CHAT_ID', 'USER_ID', 'KEY', 'ID'), values):
        if local.get('HERMES_SESSION_' + key) != value:
            raise MissingSessionBinding('Missing task-local identity')
    from hermes_constants import profile_name_for_home
    profile = local.get('HERMES_SESSION_PROFILE', '')
    if profile not in ('', profile_name_for_home(expected_home)):
        raise ValueError('Profile mismatch')
    thread = get_session_env('HERMES_SESSION_THREAD_ID', '') if topic else ''
    if thread and local.get('HERMES_SESSION_THREAD_ID') != thread:
        raise MissingSessionBinding('Missing task-local thread')
    bound = Owner(home, *values[:4], profile, thread,
                  local.get('HERMES_SESSION_MESSAGE_ID', '') if topic else '',
                  task_id if topic else '', *values[-2:])
    if topic:
        from .telegram_topic import validate_topic
        validate_topic(bound)
    elif bound.platform not in LEGACY_DM:
        ordinary_dm_source(bound)
    return bound


def dispatch_message(ctx, name, args):
    """Use native delivery, including snapshots without a registered send tool.

    The native CLI also calls send_message_tool directly. Select BEFORE sending,
    never retry another route after an ambiguous delivery error.
    """
    if name != 'send_message':
        raise ValueError('only native message delivery is supported')
    from tools.registry import registry
    if registry.get_entry(name) is not None:
        return ctx.dispatch_tool(name, args)
    from gateway.outbound.send import send_message_tool
    return send_message_tool(args)


def add_login(store, origin, fields):
    from agent.redact import register_vault_redaction_value
    validate_origin(origin)
    register_vault_redaction_value(fields['password'])
    identifier = fields['identifier'].strip()
    id_type = 'email' if '@' in identifier else 'phone' if identifier.lstrip('+').isdigit() else 'username'
    # Once native add begins, exceptions do not prove that no write occurred.
    result = {'status':'commit_unknown', 'identifier':identifier}
    try:
        meta = store.add_item('login', urlsplit(origin).netloc,
                              {'identifier': identifier, 'identifier_type': id_type, 'password': fields['password']}, origin=origin)
        result['handle'] = meta.id
        # Read back only metadata. Never resolve a secret to verify a write.
        saved = store.get_meta(meta.id)
        if saved and saved.origin == origin and saved.identifier == identifier:
            result['status'] = 'saved'
    except Exception:
        pass  # No secret-bearing exception text; never advise a blind retry.
    return result


REUSABLE_CARD_LABEL = "Hermes reusable payment v1"


def is_reusable_card(meta):
    """Only explicitly marked originless records are reusable; legacy is not opt-in."""
    return bool(meta and meta.kind == "payment" and meta.origin is None
                and meta.label == REUSABLE_CARD_LABEL)


def add_card(store, origin, fields, *, reusable=False):
    """Public native payment API only; its established schema persists CVC."""
    import re
    from .redaction import register_payment_redaction_values
    if not reusable:
        validate_origin(origin)
    if (not re.fullmatch(r'[0-9]{12,19}', fields['card_number'])
            or not re.fullmatch(r'[0-9]{3,4}', fields['cvc'])
            or not re.fullmatch(r'(0?[1-9]|1[0-2])', fields['exp_month'])
            or not re.fullmatch(r'20[0-9]{2}', fields['exp_year'])):
        return {'status': 'invalid_input'}
    # Canonical secret fields only: expiry fragments and billing are not secrets.
    register_payment_redaction_values({
        'card_number': fields['card_number'], 'cvc': fields['cvc'],
        'exp_month': fields['exp_month'], 'exp_year': fields['exp_year'],
    })
    result = {'status': 'commit_unknown'}
    try:
        meta = store.add_item('payment', REUSABLE_CARD_LABEL if reusable else urlsplit(origin).netloc,
                              fields, origin=None if reusable else origin)
        result['handle'] = meta.id
        saved = store.get_meta(meta.id)
        if (is_reusable_card(saved) if reusable else
                saved and saved.kind == 'payment' and saved.origin == origin):
            result['status'] = 'saved'
    except Exception:
        pass
    return result
