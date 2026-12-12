# Architecture Record · Day 24 · Track 3

Tài liệu thiết kế hệ thống multi-agent điều tra khiếu nại thương mại điện tử qua MCP Evidence Gateway (`src/student_agent/workflow.py`).

## 1. System overview

Hệ thống nhận đầu vào từ `inputs/<case_id>.json` qua lệnh `day24 run`, chạy hàm `solve_case(case, gateway, trace)` cho từng case độc lập, trích xuất dữ liệu thực từ MCP Evidence Gateway thông qua `ResilientGateway`, rồi ghi kết quả đã kiểm chứng vào `outputs/<case_id>.json` và dấu vết phối hợp vào `traces/trace.jsonl`.

```text
inputs/<case_id>.json
   │
   ▼  (CLI: case_received)
Coordinator (_CaseSession + intent classification)
   ├── task_assigned ──► Order/Item Agent  ──► get_order, get_order_items, get_seller
   ├── task_assigned ──► Refund Agent      ──► get_refunds
   ├── task_assigned ──► Payment Agent     ──► get_payments
   ├── task_assigned ──► Shipment Agent    ──► get_shipment
   └── task_assigned ──► Policy Agent      ──► get_policy(topic)
            │                                        │
            │  handoff + tool_result_consumed        ▼
            └──────────────────────────────► ResilientGateway ──► MCP Server (9 tools)
                                                     │
                                                     ▼
                                          Verifier (_verify_and_finalize)
                                                     │
                                                     ▼  (verification_completed -> CLI: case_finalized)
                                       outputs/<case_id>.json + traces/trace.jsonl
```

Nguyên tắc cốt lõi:
- **Zero raw data access**: Các agent chỉ nhận dữ liệu qua `ResilientGateway.call(...)`, không đọc trực tiếp dữ liệu lưu trữ của server.
- **Rules-only deterministic adjudication**: Phân loại ý định khách hàng dùng bộ từ khoá xác định (`_classify_intent`); kết luận nghiệp vụ và số tiền hoàn (BRL) được tính hoàn toàn từ MCP evidence và chính sách từ `get_policy`.

## 2. Agent ownership

Mỗi actor có phạm vi công cụ (tool permission) và trách nhiệm tách biệt; không agent chuyên trách nào được cấp quyền gọi toàn bộ 9 tool:

| Actor | Input | Công cụ MCP được phép gọi | Trách nhiệm | Output / handoff |
|---|---|---|---|---|
| `coordinator` | `case` (`case_id`, `referenced_order_ids`, `customer_message`, `received_at`) | Không gọi tool | Phân loại sơ bộ ý định khiếu nại (`delivery`, `payment`, `cancel_refund`, `general`), điều phối tuần tự theo `order_status` và kết quả từng bước, tổng hợp output nháp chuyển cho `verifier` | Emit `task_assigned`; trả kết quả cuối cùng từ `verifier` |
| `order-agent` | `case_id`, `order_id`, danh sách `seller_id` từ item | `get_order`, `get_order_items`, `get_seller` | Kiểm tra sự tồn tại và `order_status` của đơn hàng; lấy danh sách item (`price`, `freight_value`, `shipping_limit_date`, `seller_id`); tra cứu thông tin seller khi `items` không rỗng | Emit `tool_result_consumed`; `handoff` (`ORDER_FOUND`, `ORDER_NOT_FOUND`, `NO_ORDER_ID`, `ITEMS_RETRIEVED`, `ITEMS_NOT_FOUND`, `UNAVAILABLE_ITEMS_CHECKED`) |
| `refund-agent` | `case_id`, `order_id` | `get_refunds` | Kiểm tra lịch sử hoàn tiền của đơn hàng đã huỷ hoặc khi khách hỏi hoàn tiền; phát hiện bản ghi `failed` (kèm `failure_reason`), `pending` (theo SLA), hoặc chưa có yêu cầu hoàn | Emit `tool_result_consumed`; `handoff` (`REFUND_FAILED_FOUND`, `REFUND_PENDING_FOUND`, `NO_REFUND_FOUND`, `REFUND_RECORD_FOUND`, `NO_REFUND_ORDER_ACTIVE`) |
| `payment-agent` | `case_id`, `order_id` | `get_payments` | Kiểm tra các lần capture (`status == "captured"`), nhóm theo `(authorization_id, payment_value)` để phát hiện trừ tiền trùng (`duplicate_charge`), tính tổng tiền đã thu so với tổng đơn hàng | Emit `tool_result_consumed`; `handoff` (`DUPLICATE_CAPTURE_FOUND`, `PAYMENTS_NEED_ITEM_COMPARISON`, `PAYMENTS_CHECKED`, `PAYMENTS_NOT_FOUND`) |
| `shipment-agent` | `case_id`, `order_id` | `get_shipment` | Lấy thông tin vận chuyển (`shipment_id`, `carrier_id`, `handed_to_carrier_at`, `delivered_at`, `estimated_delivery_date`), phát hiện `found=false` | Emit `tool_result_consumed`; `handoff` (`SHIPMENT_FOUND`, `SHIPMENT_NOT_FOUND`) |
| `policy-agent` | `case_id`, `topic` (`refund`, `late_delivery`, `refund_sla`, `payments`, `data_sources`) | `get_policy` | Truy vấn luật nghiệp vụ cho từng nhánh (mức hoàn tiền, ngưỡng SLA 15 ngày, quy tắc xác định trễ theo ngày lịch vs bàn giao theo giờ, phân giải xung đột nguồn) | Emit `tool_result_consumed`, `policy_decided`, `handoff` (`POLICY_APPLIED`, `DATA_CONFLICT_RESOLVED`, `LATE_DELIVERY_CONFIRMED_NEED_ITEMS`) |
| `verifier` | Output nháp + tập `consumed_refs` trong case | Không gọi tool | Kiểm tra toàn bộ bất biến (invariant) trước khi chốt; hạ cấp về `insufficient_evidence` nếu vi phạm | Emit `verification_completed` (`PASS` hoặc `DOWNGRADED_<REASON>`) |

## 3. Giao tiếp giữa các agent

- **Cơ chế giao tiếp**: Trong một case, `coordinator` điều phối qua đối tượng trạng thái `_CaseSession(case_id, gateway, trace)` bằng lời gọi bất đồng bộ có cấu trúc. Mọi lời gọi tool đều đi qua `session.call_tool(agent, tool_name, **arguments)` để gắn `case_id` bắt buộc và ghi nhận `evidence_ref` vào `session.consumed_refs`.
- **Correlation theo `case_id`**: Mỗi lần gọi `solve_case` tạo một `_CaseSession` mới với `consumed_refs` riêng; `ResilientGateway` tính `idempotency_key(case_id, tool, args)` có chứa `case_id` và CLI gọi `gateway.forget_case(case_id)` trong khối `finally`, bảo đảm dữ liệu và evidence không bao giờ rò rỉ giữa các case.
- **Điều kiện handoff và luồng điều phối**:
  1. `order-agent` chạy trước (`LOOKUP_ORDER`). Nếu thiếu `referenced_order_ids` (`NO_ORDER_ID`) hoặc `found=false` (`ORDER_NOT_FOUND`) → kết luận ngay `insufficient_evidence` và chuyển `verifier`.
  2. Nếu `order_status == "canceled"` → giao `refund-agent` (`CHECK_REFUNDS`) → phân nhánh `refund_failed`, `refund_pending`, hoặc gọi thêm `payment-agent` + `policy-agent(topic="refund")` cho `canceled_order_paid`.
  3. Nếu `order_status == "unavailable"` → giao `order-agent` (`LOOKUP_ORDER_ITEMS`, kèm `get_seller` chỉ khi `items` khác rỗng) + `payment-agent` + `policy-agent(topic="refund")` → `unavailable_order_paid`.
  4. Nếu ý định là `delivery` (hoặc đơn `delivered` không có dấu hiệu thanh toán/hoàn tiền) → giao `shipment-agent` (`CHECK_SHIPMENT`) → kiểm tra xung đột nguồn (`data_sources`) → kiểm tra ngày lịch giao hàng (`late_delivery`) → nếu trễ mới giao `order-agent` lấy `items` để tính `freight_value` và so `handed_to_carrier_at` với `max(shipping_limit_date)` theo ngày và giờ.
  5. Nếu ý định là `payment` → giao `payment-agent` (`CHECK_PAYMENTS`) → nếu trùng `(authorization_id, payment_value)` chốt ngay `duplicate_charge`; nếu không trùng mới giao `order-agent` lấy `items` để so tổng tiền thu với `sum(price + freight_value)` (`payment_mismatch` vs `valid_split_payment` vs `unsupported_claim`).
- **Chống vòng lặp và timeout**: Luồng điều phối là đồ thị có hướng không chu trình (DAG) với số bước tối đa cố định cho mỗi case (tối đa 1 lần lookup mỗi domain/entity cần thiết). Timeout mỗi lời gọi MCP do `RetryPolicy.call_timeout` (60s) và `httpx2.Timeout` kiểm soát tại tầng gateway; không agent nào tự vòng lặp retry.
- **Quy tắc trace**: Trace chỉ ghi sự kiện và `decision_code` quan sát được (`task_assigned`, `tool_result_consumed`, `handoff`, `policy_decided`, `verification_completed`), tuyệt đối không ghi nội dung hội thoại, prompt, API key hay chuỗi suy luận nội bộ.

## 4. Evidence lifecycle

1. **Validate MCP response**: Mọi response từ server được `EvidenceGateway.call()` kiểm tra qua `Contracts.validate_evidence()` đối chiếu JSON Schema `mcp-evidence-response-v1.schema.json` (bắt buộc có `schema_version`, `evidence_ref` đúng mẫu `ev_...`, `result_hash`, `domain`, `data`).
2. **Ghi nhận tiêu thụ (`tool_result_consumed`)**: Ngay khi `session.call_tool(agent, tool_name, ...)` nhận evidence hợp lệ, `_CaseSession` thêm `evidence["evidence_ref"]` vào `session.consumed_refs` và emit ngay sự kiện `tool_result_consumed` với `actor=agent`, `tool_name`, và `evidence_refs=[ref]`.
3. **Liên kết vào output**: Chỉ những `evidence_ref` nằm trong `session.consumed_refs` mới được đưa vào `output["evidence_refs"]` (đã loại trùng, tối đa 30 ref) để chứng minh cho kết luận tương ứng:
   - Trường hợp `found=false` vẫn nhận `evidence_ref` hợp lệ kèm `warnings` từ server; ref này được tiêu thụ và trích dẫn làm bằng chứng của sự vắng mặt cho `insufficient_evidence`.
   - Khi áp dụng chính sách hoặc phân giải xung đột, ref từ `get_policy` được ghi thêm vào `policy_decided` và `output["evidence_refs"]`.
4. **Cô lập giữa các case**: `session.consumed_refs` có vòng đời trong một lần chạy `solve_case` duy nhất; `ResilientGateway` dùng `case_id` làm thành phần bắt buộc trong `idempotency_key` và gọi `forget_case(case_id)` sau mỗi case nên evidence không thể tái sử dụng chéo case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
|---|---|---|---|
| MCP timeout / 5xx / 429 (`TRANSIENT_MARKERS`, gồm `"503 service unavailable, try again"`) | Có: tối đa 3 lần, exponential backoff (`base_delay=0.5s`, `max_delay=8.0s`, `jitter=0.25`), `call_timeout=60.0s` (`resilience.py`) | Hết retry ném `GatewayError(transient)`; CLI cô lập case lỗi, ghi output `insufficient_evidence` / `needs_investigation`, confidence `0.2`, hoàn `0 BRL`, không dừng các case còn lại (`fallback.py`) | `verification_completed` với `decision_code="FALLBACK_TOOL_TRANSIENT"` |
| Not found (HTTP 404 hoặc `NOT_FOUND_MARKERS`), hoặc `data.found=false` | Không: lỗi `not_found` được cache âm theo idempotency key; bản ghi `data.found=false` là kết quả hợp lệ | Với `data.found=false`, specialist handoff (`ORDER_NOT_FOUND`, `SHIPMENT_NOT_FOUND`, `PAYMENTS_NOT_FOUND`) để chốt `insufficient_evidence` (confidence `0.25`–`0.3`) và giữ `evidence_ref` vắng mặt; với lỗi `not_found` từ gateway, CLI fallback `0.2` | `handoff` (`*_NOT_FOUND`) + `verification_completed` (`PASS`), hoặc `FALLBACK_TOOL_NOT_FOUND` |
| Invalid request / cross-case scope (`outside the scope of case`) | Không (`ErrorKind.INVALID_REQUEST`, cache âm) | Ném `GatewayError(invalid_request)`, CLI ghi fallback cho case lỗi; về thiết kế, luôn lấy `order_id` từ `case["referenced_order_ids"]` và id từ evidence cùng case để tránh lỗi scope | `verification_completed` với `decision_code="FALLBACK_TOOL_INVALID_REQUEST"` |
| Response sai evidence contract (`ContractError` / `ValueError`) | Không (`ErrorKind.INVALID_RESPONSE`) | Ném `GatewayError(invalid_response)`, không sử dụng payload hỏng, CLI ghi fallback `insufficient_evidence` với confidence `0.2` | `verification_completed` với `decision_code="FALLBACK_TOOL_INVALID_RESPONSE"` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc (`_classify_intent` chạy hoàn toàn theo quy tắc khi `LLM_PROVIDER` trống hoặc provider lỗi) | Không trace prompt hay nội dung LLM |
| Source conflict (`order` vs `shipment` lệch ngày giao / bàn giao / dự kiến) | Không (đây là dữ liệu bất đồng bộ giữa hai nguồn) | `shipment-agent` phát hiện sai lệch giữa hai bản ghi, kích hoạt `policy-agent` gọi `get_policy(topic="data_sources")`, chọn nguồn `shipment` làm nguồn chuẩn (`AUTHORITATIVE_CARRIER_TRACKING`) và ghi chi tiết vào `data_conflicts` | `task_assigned` (`RESOLVE_DATA_CONFLICT`), `tool_result_consumed`, `policy_decided` (`PREFER_SHIPMENT_DELIVERY_DATE`), `handoff` (`DATA_CONFLICT_RESOLVED`) |
| Invalid specialist result (vi phạm invariant của `verifier`) | Không | `_verify_and_finalize` không tự sửa số liệu cho đẹp mà hạ cấp toàn bộ kết luận về `insufficient_evidence` / `needs_investigation`, hoàn `0.0 BRL`, confidence `0.25`, giữ lại chỉ các `evidence_ref` đã thực sự tiêu thụ | `verification_completed` với `decision_code="DOWNGRADED_<REASON>"` |

## 6. Verification invariants

Trước khi trả kết quả về CLI, `_verify_and_finalize` kiểm tra 7 invariant bắt buộc; nếu bất kỳ điều kiện nào không đạt, kết luận bị hạ cấp về `insufficient_evidence`:

1. **Schema & Bounds (`INVALID_CONFIDENCE_BOUNDS`)**: `0.0 <= assessment.confidence <= 1.0`, các mảng danh sách được cắt giới hạn và khử trùng theo đúng `l3a-output-v2.schema.json`.
2. **Evidence Ownership & Claim Linkage (`UNCONSUMED_EVIDENCE_REF`)**: Mọi `evidence_ref` xuất hiện trong `output["evidence_refs"]` bắt buộc phải thuộc `session.consumed_refs` (tức đã thực sự nhận từ MCP server trong chính `case_id` này và đã được emit qua `tool_result_consumed`).
3. **Money Totals (`REFUND_TOTAL_MISMATCH`)**: Tổng `amount_brl` trong `financial_resolution.refund_lines` làm tròn 2 chữ số thập phân phải khớp chính xác với `financial_resolution.recommended_refund_brl`.
4. **Status vs Refund Consistency (`NO_ACTION_WITH_REFUND`)**: Nếu `case_status == "no_action"`, `recommended_refund_brl` phải bằng `0.0` và `refund_lines` phải rỗng.
5. **Action Consistency (`ACTION_REQUIRED_WITHOUT_ACTIONS`)**: Nếu `case_status == "action_required"`, `resolution_actions` phải khác rỗng và không chứa phần tử trùng lặp.
6. **Insufficient Evidence Consistency (`INSUFFICIENT_EVIDENCE_INCONSISTENT`)**: Nếu `primary_issue == "insufficient_evidence"`, bắt buộc `case_status == "needs_investigation"`, `recommended_refund_brl == 0.0`, và `confidence <= 0.4`.
7. **Seller Responsibility & Entity Scope (`SELLER_RESPONSIBILITY_MISMATCH`)**: Mọi mục có `party_type == "seller"` trong `root_cause_analysis.responsible_parties` phải có `party_id` khác `null` và nằm trong `affected_entities.seller_ids`; mọi `order_ids`, `item_ids`, `payment_references`, `shipment_ids` đều lấy trực tiếp từ payload MCP của case đó.

## 7. Reproducibility

- **Cấu hình model / runtime**: Chế độ xác định thuần luật (`LLM_PROVIDER=` rỗng trong `.env`, không gọi LLM ngoài, không phụ thuộc seed ngẫu nhiên trong `solve_case`).
- **Phiên bản & gói phụ thuộc**: Python `>=3.11` (chạy trên Python 3.12.10), cài editable từ `pyproject.toml` (`httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `mcp>=2,<3`, `python-dotenv>=1.1,<2`, `pytest>=8.4,<9`, `ruff>=0.12,<1`, `kaggle>=1.7`).
- **Concurrency & Gateway Policy**: `day24 run` xử lý tuần tự 100 case trong `case-set.json` (`l3a` / `olist-v2`); `ResilientGateway` dùng `RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=8.0, jitter=0.25, call_timeout=60.0)`. Backoff jitter sử dụng `random.Random()` mặc định (trong `day24 simulate` có thể cố định hoặc bỏ `sleep` cho kiểm thử offline).
- **Lệnh tái lập kết quả**:
  1. Khởi động gateway: `day24 mock-server` (mặc định `fault_rate=0.0`, `127.0.0.1:8001/mcp`) hoặc `--fault-rate 0.05` / `0.2` cho thí nghiệm độ bền.
  2. Chạy toàn bộ 100 case: `day24 run --note "<condition>"`.
  3. Kiểm tra schema và đóng gói: `day24 validate`, `day24 package`, `day24 verify --mssv 2A202603573`.
  4. Kiểm thử offline không cần mạng/server: `day24 simulate` và `pytest -q`.
- **Giới hạn tài nguyên & bảo mật**: Chạy hoàn toàn trên CPU nội bộ; `.env` (chứa `MCP_API_KEY=sk-team-2A202603573_...`) nằm trong `.gitignore` và không bao giờ được commit hay ghi vào trace/output.
