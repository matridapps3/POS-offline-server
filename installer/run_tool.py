"""What offline-server-tool.exe runs: the secret commands, in a console.

offline-server-tool secret status
offline-server-tool secret set db_key --generate
"""

import sys

from offline_server.secrets_store import secret_command

args = sys.argv[1:]
if args[:1] == ["secret"]:
    args = args[1:]
sys.exit(secret_command(args))
