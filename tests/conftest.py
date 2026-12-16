"""Pytest session configuration: install fast Textual idle yields for pilot tests."""
try:
    from tests.fast_textual import install as _install_fast_textual
except ModuleNotFoundError:
    from fast_textual import install as _install_fast_textual

_install_fast_textual()
