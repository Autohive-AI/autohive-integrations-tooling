"""Run the generated chained Bitly action locally with offline HTTP responses."""

import argparse
import asyncio
import importlib.util
import json
from pathlib import Path
from secrets import token_urlsafe
from unittest.mock import AsyncMock, MagicMock

from autohive_integrations_sdk import FetchResponse, ResultType


async def run(directory):
    path = directory / "bitly_generated.py"
    spec = importlib.util.spec_from_file_location("bitly_generated_local_demo", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    context = MagicMock()
    context.auth = {"auth_type": "Custom", "credentials": {"access_token": token_urlsafe()}}
    context.fetch = AsyncMock(
        side_effect=[
            FetchResponse(status=200, headers={}, data={"id": "bit.ly/example", "long_url": "https://example.com/"}),
            FetchResponse(status=200, headers={}, data={"total_clicks": 12, "unit": "day", "units": -1}),
        ]
    )
    result = await module.bitly_generated.execute_action(
        "expand_and_get_clicks",
        {"bitlink": "bit.ly/example", "unit": "day", "units": -1},
        context,
    )
    if result.type != ResultType.ACTION:
        raise RuntimeError(f"Local demonstration failed: {result.type}")
    print(
        json.dumps(
            {
                "mode": "offline",
                "action": "expand_and_get_clicks",
                "calls": context.fetch.await_count,
                "data": result.result.data,
            },
            indent=2,
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--integration", type=Path, default=Path(__file__).resolve().parents[3] / "build" / "bitly-generated"
    )
    args = parser.parse_args()
    asyncio.run(run(args.integration))


if __name__ == "__main__":
    main()
