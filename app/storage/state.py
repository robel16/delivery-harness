import asyncio 
from dataclasses import dataclass, field
from typing import Any

@dataclass
class OrderRecord:
     order_id: str
     run_id: str
     kind: str  # "new_product" | "change"
     product_id: str
     client_name: str
     request_text: str
     world: dict[str, Any]
     virtual_now: str
     model_gateway: dict[str, Any] | None = None
     state: str = "queued"      # queued | discovering | building | testing | deploying | live | failed
     stage: str = "init"
     note: str = ""
     release: str | None = None

class HarnessState:
    def __init__(self):
        self.orders: dict[str, OrderRecord] = {}
        self.order_responses: dict[str, dict[str, Any]] = {}
        self.deliveries: dict[str, dict[str, Any]] = {}
        self.webhook_results: dict[str, dict[str, Any]] = {}
        self.active_versions: dict[str, str] = {}  # product_id -> version (e.g. "v1")
        self._delivery_locks: dict[str, asyncio.Lock] = {}
        self._order_lock = asyncio.Lock()

    def get_delivery_lock(self, request_id: str) -> asyncio.Lock:
        if request_id not in self._delivery_locks:
            self._delivery_locks[request_id] = asyncio.Lock()
        return self._delivery_locks[request_id]

    async def register_order(self, record: OrderRecord) -> tuple[OrderRecord, bool]:
        """Returns (record, is_new). Same order_id twice returns (existing, False)."""
        async with self._order_lock:
            if record.order_id in self.orders:
                return self.orders[record.order_id], False
            self.orders[record.order_id] = record
            return record, True