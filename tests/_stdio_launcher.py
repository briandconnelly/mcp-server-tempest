"""Run the real stdio server with the REST base URL pointed at a loopback
fixture server. Test-only: the base URL deliberately has no environment
override in the product, so a configured token can't be redirected."""

import sys

import mcp_server_tempest.rest as rest
from mcp_server_tempest import main

rest._BASE_URL = sys.argv[1]
main()
