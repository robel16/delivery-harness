import asyncio
import os
import uuid
from typing import Any

import uvicorn
from dotenv import load_dotenv
from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.factory.auth import SimHoursAuthMiddleware
from app.storage.state import HarnessState, OrderRecord

load_dotenv()

mcp = FastMCP("Verified Delivery Harness")
state = HarnessState()

async def run_order_pipeline(record: OrderRecord) -> None:
    """Background pipeline: Discovery -> Build -> Test -> Deploy (we'll build this in Lesson 3!)."""
    try:
        record.state = "discovering"
        record.stage = "discovery"
        record.note = "Started background pipeline"
        await asyncio.sleep(0.5)

        version = "v2" if record.kind == "change" else "v1"
        state 