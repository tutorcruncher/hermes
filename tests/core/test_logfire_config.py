import importlib
from unittest.mock import patch

from app.core.config import settings


def test_logfire_console_exporter_disabled(monkeypatch):
    """Logfire must not write spans to stdout: a closed log pipe raises BrokenPipeError."""
    monkeypatch.setattr(settings, 'logfire_token', 'test-token')
    monkeypatch.setattr(settings, 'logfire_environment', 'test')
    monkeypatch.setattr(settings, 'sentry_dsn', None)

    import app.main as main_module

    try:
        with (
            patch('logfire.configure') as configure,
            patch('logfire.instrument_httpx'),
            patch('logfire.instrument_fastapi'),
            patch('logfire.LogfireLoggingHandler'),
        ):
            importlib.reload(main_module)
        configure.assert_called_once()
        assert configure.call_args.kwargs['console'] is False
    finally:
        importlib.reload(main_module)
