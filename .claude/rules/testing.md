---
paths:
  - "tests/**/*"
---

# Testing

- Test servers over a real socket on 127.0.0.1 with a free port. Mocks of pymodbus
  once hid that every Modbus read failed.
- Home Assistant: use `httpx_mock` (pytest-httpx) or the fake with a clock in
  `tests/test_meter_safety.py`. Never contact a real one.
- Async tests need no marker (`asyncio_mode = auto`). Other markers must be in
  `pytest.ini`.
