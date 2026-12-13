"""PyHook: multi-tenant webhook delivery on FastAPI, PostgreSQL and PyQueue."""

import asyncio
import sys


def main() -> None:
    """`pyhook create-tenant <name>` creates a tenant and prints its API key."""
    from pyhook.db import create_tenant  # imported here so `import pyhook` stays side-effect free

    if len(sys.argv) != 3 or sys.argv[1] != "create-tenant":
        sys.exit("usage: pyhook create-tenant <name>")
    print(asyncio.run(create_tenant(sys.argv[2])))
