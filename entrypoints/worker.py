import asyncio

import mistralai.workflows as workflows

from credit_worker import workflow_defs  # noqa: F401


async def main() -> None:
    workflow_classes = workflows.discover_all_workflows_in_package(
        "credit_worker.workflow_defs"
    )
    await workflows.run_worker(workflow_classes)


if __name__ == "__main__":
    asyncio.run(main())
