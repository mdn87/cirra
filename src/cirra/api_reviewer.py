"""Direct HTTPS structured-output reviewers for Anthropic Messages and OpenAI Responses APIs.

Kept separate from cirra.dispatch and cirra.provenance so observer-hashed files
remain byte-identical across releases. Uses Python stdlib HTTPS only, refuses
redirects, sends zero tools, and enforces strict pre-spend vs uncertain fallback
classification.
"""

import http.client
import json
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from cirra.dispatch import instructions
from cirra.domain import CirraError, canonical
from cirra.quorum import QuorumUnavailable
from cirra.reviewer import unique_object
from cirra.wire_schema import WIRE_SCHEMA_VERSION, review_wire_schema

API_PROVENANCE = "https_api"
ANTHROPIC_PROTOCOL = "cirra.anthropic.messages.v1"
OPENAI_PROTOCOL = "cirra.openai.responses.v1"
ANTHROPIC_VERSION = "2023-06-01"
MIN_OUTPUT_TOKENS = 512
CHUNK_SIZE = 65536
SNAPSHOT_SUFFIX = re.compile(r"^(?:[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})$")

PROVIDER_PROTOCOLS = {
    "anthropic_api": ANTHROPIC_PROTOCOL,
    "openai_api": OPENAI_PROTOCOL,
}


def api_instructions(config):
    """Trusted system instructions including local validation bounds omitted from wire schema."""
    return (
        f"{instructions(config)} "
        f"Return at most {config.max_findings} findings and at most 100 notes. "
        "Keep each finding title under 300 characters and each evidence or note under 4000 "
        "characters. Every finding's start_line and end_line must be positive integers "
        "(end_line >= start_line) within the exact captured line numbers of the chosen diff side."
    )


@dataclass(frozen=True)
class ModelPricing:
    input_per_mtok_usd: float
    output_per_mtok_usd: float
    max_output_tokens: int
    max_context_tokens: int


# Conservative USD per 1M token rates for pre-send budget bounding and cost estimates.
MODEL_PRICING = {
    # Anthropic Claude models
    "claude-sonnet-5-5": ModelPricing(3.0, 15.0, 16384, 200000),
    "claude-sonnet-4-6": ModelPricing(3.0, 15.0, 16384, 200000),
    "claude-sonnet-4-5": ModelPricing(3.0, 15.0, 16384, 200000),
    "claude-sonnet-4-5-20250929": ModelPricing(3.0, 15.0, 16384, 200000),
    "claude-opus-5-5": ModelPricing(15.0, 75.0, 16384, 200000),
    "claude-opus-4-6": ModelPricing(15.0, 75.0, 16384, 200000),
    "claude-opus-4-5": ModelPricing(15.0, 75.0, 16384, 200000),
    "claude-haiku-4-5": ModelPricing(1.0, 5.0, 8192, 200000),
    "claude-haiku-4-5-20251001": ModelPricing(1.0, 5.0, 8192, 200000),
    # OpenAI models
    "gpt-5.4": ModelPricing(2.5, 15.0, 16384, 400000),
    "gpt-5.2": ModelPricing(2.0, 12.0, 16384, 400000),
    "gpt-5.1": ModelPricing(2.0, 10.0, 16384, 400000),
    "gpt-5": ModelPricing(2.0, 10.0, 16384, 400000),
    "gpt-5-mini": ModelPricing(0.5, 2.0, 16384, 400000),
    "gpt-4.1": ModelPricing(2.0, 8.0, 16384, 1000000),
    "gpt-4.1-mini": ModelPricing(0.4, 1.6, 16384, 1000000),
    "o4-mini": ModelPricing(1.1, 4.4, 16384, 200000),
    "o3": ModelPricing(2.0, 8.0, 16384, 200000),
}


class PreCallUnavailable(CirraError):
    """Proven pre-transmission failure; safe to fall through to the next tier."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class DefinitiveProviderRejection(CirraError):
    """Completely framed, allowlisted non-billable vendor rejection; safe to fall through."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class AllTiersUnavailable(CirraError):
    """Every configured API tier was skipped or definitively refused with zero uncertain spend."""

    def __init__(self, message, skipped_tiers):
        super().__init__(message)
        self.skipped_tiers = list(skipped_tiers)


def model_matches(pinned, returned):
    """Accept exact pinned model ID or its dated snapshot (e.g. model-YYYYMMDD / YYYY-MM-DD)."""
    if not isinstance(returned, str) or not returned:
        return False
    if returned == pinned:
        return True
    prefix = pinned + "-"
    if returned.startswith(prefix):
        return bool(SNAPSHOT_SUFFIX.fullmatch(returned[len(prefix) :]))
    return False


def pricing_for(model):
    if model in MODEL_PRICING:
        return MODEL_PRICING[model]
    for base, pricing in MODEL_PRICING.items():
        if model_matches(base, model):
            return pricing
    return None


def compute_output_cap(model, serialized_input_bytes, budget_usd):
    """Compute worst-case bounded output tokens from serialized UTF-8 byte count and budget."""
    pricing = pricing_for(model)
    if pricing is None:
        raise PreCallUnavailable(
            "unknown_pricing", f"no configured pricing table entry for {model}"
        )
    # Conservative 1 token <= 1 UTF-8 byte upper bound for pre-send spend reservation.
    worst_input_tokens = max(1, int(serialized_input_bytes))
    if worst_input_tokens + MIN_OUTPUT_TOKENS > pricing.max_context_tokens:
        raise PreCallUnavailable(
            "context_exceeded", "serialized review input exceeds model context budget"
        )
    worst_input_usd = (worst_input_tokens * pricing.input_per_mtok_usd) / 1_000_000.0
    remaining_usd = float(budget_usd) - worst_input_usd
    if remaining_usd <= 0:
        raise PreCallUnavailable(
            "budget_insufficient", "worst-case input cost exceeds review_budget_usd"
        )
    budget_output_tokens = int((remaining_usd * 1_000_000.0) / pricing.output_per_mtok_usd)
    context_output_tokens = pricing.max_context_tokens - worst_input_tokens
    output_cap = min(pricing.max_output_tokens, budget_output_tokens, context_output_tokens)
    if output_cap < MIN_OUTPUT_TOKENS:
        raise PreCallUnavailable(
            "budget_insufficient", "remaining review budget cannot cover minimum output tokens"
        )
    return output_cap, pricing


def estimate_cost_usd(pricing, input_tokens, output_tokens):
    if type(input_tokens) is not int or type(output_tokens) is not int:
        return None
    if input_tokens < 0 or output_tokens < 0:
        return None
    return round(
        (input_tokens * pricing.input_per_mtok_usd + output_tokens * pricing.output_per_mtok_usd)
        / 1_000_000.0,
        6,
    )


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("reviewer deadline exceeded")
    return left


def _resolve_addresses(host, port, deadline):
    """Run DNS resolution in a daemon thread bounded by the shared monotonic deadline."""
    result = {}
    done = threading.Event()

    def lookup():
        try:
            result["addrs"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            result["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=lookup, name="cirra-dns-lookup", daemon=True)
    thread.start()
    if not done.wait(_remaining(deadline)):
        raise TimeoutError("reviewer deadline exceeded during DNS lookup")
    if "error" in result:
        raise PreCallUnavailable("dns_failed", "reviewer endpoint DNS resolution failed")
    addrs = result.get("addrs") or []
    if not addrs:
        raise PreCallUnavailable("dns_failed", "reviewer endpoint returned no addresses")
    return addrs


class _BoundedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection with shared-deadline DNS and sequential address connection."""

    def __init__(self, host, port, *, context, deadline):
        super().__init__(host, port, timeout=max(0.1, deadline - time.monotonic()), context=context)
        self._deadline = deadline

    def connect(self):
        addrs = _resolve_addresses(self.host, self.port, self._deadline)
        last_error = None
        raw_sock = None
        for family, socktype, proto, _, sockaddr in addrs:
            left = _remaining(self._deadline)
            candidate = None
            try:
                candidate = socket.socket(family, socktype, proto)
                candidate.settimeout(left)
                candidate.connect(sockaddr)
                raw_sock = candidate
                break
            except TimeoutError as exc:
                if candidate is not None:
                    candidate.close()
                last_error = exc
                if time.monotonic() >= self._deadline:
                    raise TimeoutError("reviewer deadline exceeded during connect") from None
            except OSError as exc:
                if candidate is not None:
                    candidate.close()
                last_error = exc
        if raw_sock is None:
            raise PreCallUnavailable(
                "connect_failed", "could not connect to reviewer endpoint"
            ) from last_error
        try:
            raw_sock.settimeout(_remaining(self._deadline))
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except TimeoutError:
            raw_sock.close()
            raise TimeoutError("reviewer deadline exceeded during TLS handshake") from None
        except OSError as exc:
            raw_sock.close()
            raise PreCallUnavailable(
                "tls_failed", "TLS handshake with reviewer endpoint failed"
            ) from exc


def _default_connection(host, port, deadline):
    context = ssl.create_default_context()
    return _BoundedHTTPSConnection(host, port, context=context, deadline=deadline)


def _abort_connection(conn, timed_out):
    """Forcibly unblock any in-flight socket write, header parse, or body read on deadline."""
    timed_out.set()
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    try:
        conn.close()
    except Exception:
        pass


def _read_framed_response(response, deadline, max_wire_bytes, *, timed_out=None):
    """Read response body under strict framing and byte caps; return (body_bytes, well_framed)."""
    cl_headers = [v.strip() for v in response.headers.get_all("Content-Length") or []]
    te_headers = [v.strip().lower() for v in response.headers.get_all("Transfer-Encoding") or []]
    if cl_headers and te_headers:
        raise CirraError(
            "ambiguous HTTP response framing (both Content-Length and Transfer-Encoding)"
        )
    expected_length = None
    well_framed = False
    if cl_headers:
        if len(set(cl_headers)) != 1 or not cl_headers[0].isdigit():
            raise CirraError("invalid Content-Length header from reviewer endpoint")
        expected_length = int(cl_headers[0])
        if expected_length > max_wire_bytes:
            raise CirraError("reviewer response exceeds maximum wire byte limit")
        well_framed = True
    elif te_headers:
        if te_headers != ["chunked"]:
            raise CirraError("unsupported Transfer-Encoding from reviewer endpoint")
        well_framed = True

    chunks = bytearray()
    reader = getattr(response, "read1", response.read)
    try:
        while True:
            if timed_out is not None and timed_out.is_set():
                raise TimeoutError("reviewer deadline exceeded")
            left = _remaining(deadline)
            if response.fp is not None and hasattr(response.fp, "raw"):
                sock = getattr(response.fp.raw, "_sock", None)
                if sock is not None:
                    sock.settimeout(left)
            piece = reader(min(CHUNK_SIZE, max_wire_bytes - len(chunks) + 1))
            if timed_out is not None and timed_out.is_set():
                raise TimeoutError("reviewer deadline exceeded")
            if not piece:
                break
            chunks.extend(piece)
            if len(chunks) > max_wire_bytes:
                raise CirraError("reviewer response exceeds maximum wire byte limit")
    except http.client.IncompleteRead as exc:
        if timed_out is not None and timed_out.is_set():
            raise TimeoutError("reviewer deadline exceeded") from None
        raise CirraError("incomplete chunked response from reviewer endpoint") from exc
    if timed_out is not None and timed_out.is_set():
        raise TimeoutError("reviewer deadline exceeded")
    if expected_length is not None and len(chunks) != expected_length:
        raise CirraError("truncated response body from reviewer endpoint")
    return bytes(chunks), well_framed


def _classify_rejection(kind, status, body, well_framed):
    """Raise DefinitiveProviderRejection ONLY for framed, allowlisted non-billable vendor errors."""
    if not well_framed or status not in (401, 429):
        return
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return
    if not isinstance(payload, dict):
        return
    err = payload.get("error")
    if not isinstance(err, dict):
        return
    err_type = err.get("type")
    err_code = err.get("code")
    if kind == "anthropic_api":
        if status == 401 and err_type == "authentication_error":
            raise DefinitiveProviderRejection(
                "anthropic_auth_rejected", "Anthropic API rejected credentials (401)"
            )
        if status == 429 and err_type == "rate_limit_error":
            raise DefinitiveProviderRejection(
                "anthropic_rate_limited", "Anthropic API rate limit rejected request (429)"
            )
    elif kind == "openai_api":
        if status == 401 and (err_code == "invalid_api_key" or err_type == "invalid_request_error"):
            raise DefinitiveProviderRejection(
                "openai_auth_rejected", "OpenAI API rejected credentials (401)"
            )
        if status == 429 and (
            err_type in ("insufficient_quota", "rate_limit_error")
            or err_code in ("insufficient_quota", "rate_limit_exceeded")
        ):
            raise DefinitiveProviderRejection(
                "openai_quota_or_rate_limited",
                "OpenAI API quota or rate limit rejected request (429)",
            )


def _post_json(
    kind,
    endpoint,
    headers,
    payload_bytes,
    *,
    deadline,
    max_wire_bytes,
    ownership_check=None,
    connection_factory=None,
):
    parsed = urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.hostname:
        raise CirraError("API reviewer endpoint must be an explicit HTTPS URL")
    port = parsed.port or 443
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    factory = connection_factory or _default_connection
    conn = factory(parsed.hostname, port, deadline)
    transmitted = False
    timed_out = threading.Event()
    timer = None
    try:
        try:
            conn.connect()
        except (PreCallUnavailable, TimeoutError, QuorumUnavailable):
            raise
        except OSError as exc:
            raise PreCallUnavailable(
                "connect_failed", "could not connect to reviewer endpoint"
            ) from exc
        if ownership_check is not None:
            ownership_check()
        left = _remaining(deadline)
        if getattr(conn, "sock", None) is not None:
            conn.sock.settimeout(left)
        timer = threading.Timer(left, _abort_connection, args=(conn, timed_out))
        timer.daemon = True
        timer.start()
        transmitted = True
        req_headers = {
            "Host": parsed.netloc,
            "Content-Length": str(len(payload_bytes)),
            "Accept-Encoding": "identity",
            "Connection": "close",
            **headers,
        }
        conn.request("POST", path, body=payload_bytes, headers=req_headers)
        if getattr(conn, "sock", None) is not None:
            conn.sock.settimeout(_remaining(deadline))
        response = conn.getresponse()
        status = response.status
        if 300 <= status < 400:
            raise CirraError(f"unexpected HTTP redirect ({status}) from reviewer endpoint")
        body, well_framed = _read_framed_response(
            response, deadline, max_wire_bytes, timed_out=timed_out
        )
        if status == 200:
            return body
        _classify_rejection(kind, status, body, well_framed)
        raise CirraError(f"reviewer API returned HTTP {status}")
    except (PreCallUnavailable, DefinitiveProviderRejection, QuorumUnavailable, TimeoutError):
        raise
    except CirraError:
        if timed_out.is_set():
            raise TimeoutError("reviewer deadline exceeded") from None
        raise
    except Exception as exc:
        if timed_out.is_set():
            raise TimeoutError("reviewer deadline exceeded") from None
        if not transmitted:
            raise PreCallUnavailable(
                "pre_send_error", "reviewer request failed before send"
            ) from exc
        raise CirraError("reviewer HTTPS call failed after transmission") from exc
    finally:
        if timer is not None:
            timer.cancel()
        try:
            conn.close()
        except Exception:
            pass


def _extract_anthropic(spec, body, pricing):
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object)
        if not isinstance(data, dict):
            raise ValueError()
        response_id = data.get("id")
        returned_model = data.get("model")
        if (
            not isinstance(response_id, str)
            or not response_id
            or not model_matches(spec.model, returned_model)
            or data.get("stop_reason") != "end_turn"
        ):
            raise ValueError()
        content = data.get("content")
        if not isinstance(content, list) or len(content) != 1:
            raise ValueError()
        block = content[0]
        if (
            not isinstance(block, dict)
            or block.get("type") != "text"
            or not isinstance(block.get("text"), str)
        ):
            raise ValueError()
        parsed_review = json.loads(block["text"], object_pairs_hook=unique_object)
        if not isinstance(parsed_review, dict):
            raise ValueError()
    except (UnicodeDecodeError, ValueError, KeyError, TypeError, RecursionError, CirraError):
        raise CirraError("Anthropic API did not return valid completed structured output") from None
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
    cost = (
        estimate_cost_usd(pricing, usage.get("input_tokens"), usage.get("output_tokens"))
        if usage
        else None
    )
    return canonical(parsed_review), response_id, returned_model, usage, cost


def _extract_openai(spec, body, pricing):
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object)
        if not isinstance(data, dict):
            raise ValueError()
        response_id = data.get("id")
        returned_model = data.get("model")
        if (
            not isinstance(response_id, str)
            or not response_id
            or not model_matches(spec.model, returned_model)
            or data.get("status") != "completed"
            or data.get("incomplete_details") is not None
        ):
            raise ValueError()
        output = data.get("output")
        if not isinstance(output, list):
            raise ValueError()
        texts = []
        for item in output:
            if not isinstance(item, dict):
                raise ValueError()
            item_type = item.get("type")
            if item_type == "reasoning":
                continue
            if item_type != "message":
                raise ValueError()
            parts = item.get("content")
            if not isinstance(parts, list):
                raise ValueError()
            for part in parts:
                if not isinstance(part, dict):
                    raise ValueError()
                if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                    texts.append(part["text"])
                else:
                    raise ValueError()
        if len(texts) != 1:
            raise ValueError()
        parsed_review = json.loads(texts[0], object_pairs_hook=unique_object)
        if not isinstance(parsed_review, dict):
            raise ValueError()
    except (UnicodeDecodeError, ValueError, KeyError, TypeError, RecursionError, CirraError):
        raise CirraError("OpenAI API did not return valid completed structured output") from None
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
    cost = (
        estimate_cost_usd(pricing, usage.get("input_tokens"), usage.get("output_tokens"))
        if usage
        else None
    )
    return canonical(parsed_review), response_id, returned_model, usage, cost


class ChainApiReviewer:
    """Execute an ordered chain of direct HTTPS API reviewers under a single shared deadline."""

    def __init__(self, config, credential, *, ownership_check=None, connection_factory=None):
        self.config = config
        self.credential = credential
        self.ownership_check = ownership_check
        self.connection_factory = connection_factory
        self.metadata = {}

    def _call_tier(self, tier_index, spec, packet, deadline):
        from cirra.config import PROVIDER_CREDENTIALS

        env_var = PROVIDER_CREDENTIALS[spec.kind]
        api_key = None
        if self.credential is not None:
            try:
                api_key = self.credential(env_var)
            except CirraError:
                api_key = None
        if not isinstance(api_key, str) or not api_key.strip():
            raise PreCallUnavailable(
                "missing_credential", f"reviewer credential {env_var} is unavailable"
            )
        api_key = api_key.strip()
        system_prompt = api_instructions(self.config)
        user_payload = canonical(packet)
        schema = review_wire_schema()

        # Estimate full serialized request size before setting output cap.
        if spec.kind == "anthropic_api":
            probe_body = {
                "model": spec.model,
                "max_tokens": MIN_OUTPUT_TOKENS,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_payload}],
                "output_config": {"format": {"type": "json_schema", "schema": schema}},
            }
            output_cap, pricing = compute_output_cap(
                spec.model,
                len(json.dumps(probe_body, ensure_ascii=True).encode("utf-8")),
                self.config.review_budget_usd,
            )
            probe_body["max_tokens"] = output_cap
            headers = {
                "x-api-key": api_key,
                "anthropic-version": ANTHROPIC_VERSION,
                "content-type": "application/json",
                "accept": "application/json",
            }
            extractor = _extract_anthropic
        elif spec.kind == "openai_api":
            probe_body = {
                "model": spec.model,
                "max_output_tokens": MIN_OUTPUT_TOKENS,
                "instructions": system_prompt,
                "input": user_payload,
                "store": False,
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "cirra_review",
                        "strict": True,
                        "schema": schema,
                    }
                },
            }
            output_cap, pricing = compute_output_cap(
                spec.model,
                len(json.dumps(probe_body, ensure_ascii=True).encode("utf-8")),
                self.config.review_budget_usd,
            )
            probe_body["max_output_tokens"] = output_cap
            headers = {
                "Authorization": f"Bearer {api_key}",
                "content-type": "application/json",
                "accept": "application/json",
            }
            extractor = _extract_openai
        else:
            raise CirraError(f"unsupported API reviewer kind: {spec.kind}")

        payload_bytes = json.dumps(probe_body, ensure_ascii=True).encode("utf-8")
        max_wire_bytes = max(self.config.max_response_bytes * 4, 262144)
        body = _post_json(
            spec.kind,
            spec.endpoint,
            headers,
            payload_bytes,
            deadline=deadline,
            max_wire_bytes=max_wire_bytes,
            ownership_check=self.ownership_check,
            connection_factory=self.connection_factory,
        )
        return extractor(spec, body, pricing)

    def review(self, packet):
        deadline = time.monotonic() + self.config.review_timeout_seconds
        skipped_tiers = []
        chain = self.config.reviewer_chain
        for index, spec in enumerate(chain):
            if self.ownership_check is not None:
                self.ownership_check()
            if time.monotonic() >= deadline:
                if index == 0:
                    raise TimeoutError("reviewer deadline exceeded")
                skipped_tiers.append(
                    {
                        "tier_index": index,
                        "kind": spec.kind,
                        "model": spec.model,
                        "reason": "deadline_exhausted",
                    }
                )
                break
            try:
                raw, response_id, returned_model, usage, cost = self._call_tier(
                    index, spec, packet, deadline
                )
            except (PreCallUnavailable, DefinitiveProviderRejection) as exc:
                skipped_tiers.append(
                    {
                        "tier_index": index,
                        "kind": spec.kind,
                        "model": spec.model,
                        "reason": exc.code,
                    }
                )
                continue
            cost_note = (
                f"Estimated API cost ${cost:.4f} USD from measured vendor token usage."
                if cost is not None
                else "Measured vendor token usage unavailable; API cost not estimated."
            )
            self.metadata = {
                "session": {
                    "tool": spec.kind,
                    "id": response_id,
                    "model": returned_model,
                    "pinned_model": spec.model,
                    "provenance": API_PROVENANCE,
                },
                "executed_reviewer": {
                    "kind": spec.kind,
                    "endpoint": spec.endpoint,
                    "model": spec.model,
                    "resolved_model": returned_model,
                    "version": PROVIDER_PROTOCOLS[spec.kind],
                    "tier_index": index,
                },
                "skipped_tiers": skipped_tiers,
                "usage": usage,
                "cost": cost,
                "cost_note": cost_note,
                "isolation": (
                    "Direct HTTPS API with zero tools, strict JSON schema, and redirects refused"
                ),
                "wire_schema_version": WIRE_SCHEMA_VERSION,
            }
            return raw
        raise AllTiersUnavailable(
            "all configured API reviewer tiers were unavailable or refused pre-billing",
            skipped_tiers,
        )
