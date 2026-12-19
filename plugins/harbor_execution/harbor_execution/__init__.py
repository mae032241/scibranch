"""Optional host provider; importing it does not import Harbor or contact Docker."""
import sys


HARBOR_VERSION = '0.25.0'


def supported_host(sdk_version):
    """Host Python only. The Docker execution environment remains Linux."""
    return sdk_version == HARBOR_VERSION and sys.platform in ('linux', 'darwin')
