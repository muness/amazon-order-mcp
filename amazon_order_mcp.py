#!/usr/bin/env python3
"""MCP server wrapper for amazon-orders library."""

import os
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Optional, Any

# Run blocking amazon-orders/Playwright Sync API work off FastMCP's asyncio event loop thread
_worker_executor = ThreadPoolExecutor(max_workers=1)


def _run_in_worker(fn, *args, **kwargs):
    return _worker_executor.submit(fn, *args, **kwargs).result()

from mcp.server.fastmcp import FastMCP
from dotenv import load_dotenv

from amazonorders.session import AmazonSession
from amazonorders.orders import AmazonOrders
try:
    from amazonorders.session import IODefault
except ImportError:
    from amazonauth.session import IODefault
try:
    from amazonorders.conf import AmazonOrdersConfig
except ImportError:
    AmazonOrdersConfig = None

# Load .env from current directory if it exists
load_dotenv()

# Initialize MCP server
mcp = FastMCP(name="amazon-orders")

DEFAULT_INVOICE_DIR = Path.home() / "Downloads" / "amazon-invoices"
UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue"})

# Global session cache
_session: Optional[AmazonSession] = None
_orders_client: Optional[AmazonOrders] = None
_pending_otp_request: bool = False


class OTPRequiredError(Exception):
    """Raised when OTP code is needed for authentication."""
    pass


class MCPIOHandler(IODefault):
    """Custom IO handler that captures OTP prompts instead of blocking."""

    def __init__(self, otp_code: Optional[str] = None):
        self.otp_code = otp_code
        self.otp_requested = False

    def prompt(self, msg: str, type: Optional[Any] = None, **kwargs: Any) -> Any:
        # Check if this is an OTP prompt
        if "otp" in msg.lower() or "code" in msg.lower() or "verification" in msg.lower():
            self.otp_requested = True
            if self.otp_code:
                return self.otp_code
            raise OTPRequiredError("OTP_REQUIRED")
        # For other prompts, raise with the message
        raise ValueError(f"Interactive prompt required: {msg}")

    def echo(self, msg: str, **kwargs: Any) -> None:
        pass  # Suppress echo output in MCP context


def get_orders_client(otp_code: Optional[str] = None, debug: bool = False) -> AmazonOrders:
    """Get or create an authenticated AmazonOrders client."""
    global _session, _orders_client, _pending_otp_request

    if _orders_client is not None and not _pending_otp_request:
        return _orders_client

    username = os.environ.get("AMAZON_USERNAME")
    password = os.environ.get("AMAZON_PASSWORD")
    otp_secret = os.environ.get("AMAZON_OTP_SECRET_KEY") or os.environ.get("AMAZON_OTP_SECRET")

    if not username or not password:
        raise ValueError(
            "AMAZON_USERNAME and AMAZON_PASSWORD environment variables must be set. "
            f"Found: username={'set' if username else 'NOT SET'}, password={'set' if password else 'NOT SET'}"
        )

    io_handler = MCPIOHandler(otp_code=otp_code)

    session_kwargs: dict[str, Any] = {
        "otp_secret_key": otp_secret,
        "io": io_handler,
        "debug": debug,
    }
    if AmazonOrdersConfig is not None:
        config_data: dict[str, Any] = {}
        domain = os.environ.get("AMAZON_DOMAIN") or os.environ.get("AMAZON_BASE_URL")
        if domain:
            config_data["domain"] = domain
        try:
            import playwright  # noqa: F401
            config_data["auth_forms_classes"] = [
                "amazonauth.contrib.browser.playwright.PlaywrightAcicForm",
                "amazonauth.contrib.browser.playwright.PlaywrightJSAuthForm",
                "amazonauth.contrib.browser.playwright.PlaywrightManualWafForm",
            ]
        except ImportError:
            pass
        if config_data:
            session_kwargs["config"] = AmazonOrdersConfig(data=config_data)

    _session = AmazonSession(
        username,
        password,
        **session_kwargs,
    )

    try:
        _session.login()
        _pending_otp_request = False
    except OTPRequiredError:
        _pending_otp_request = True
        raise
    except Exception as e:
        if io_handler.otp_requested:
            _pending_otp_request = True
        raise

    _orders_client = AmazonOrders(_session)
    return _orders_client


@mcp.tool()
def amazon_login(otp_code: Optional[str] = None, debug: bool = False) -> str:
    """
    Login to Amazon. CALL THIS FIRST before using other amazon tools.
    If 2FA is enabled, you must provide the current OTP code from your authenticator app.

    Args:
        otp_code: Your current 6-digit OTP code from your authenticator app (required if 2FA is enabled).
        debug: If True, enable debug mode to see what's happening during auth.

    Returns:
        Success message or error details.
    """
    global _orders_client, _session, _pending_otp_request

    # Reset session to force re-login
    _orders_client = None
    _session = None

    try:
        _run_in_worker(get_orders_client, otp_code=otp_code, debug=debug)
        return "Successfully logged in to Amazon."
    except OTPRequiredError:
        _pending_otp_request = True
        return (
            "OTP_REQUIRED: Amazon 2FA is enabled and requires a one-time password. "
            "ASK THE USER for their current 6-digit OTP code from their authenticator app, "
            "then call amazon_login again with the otp_code parameter."
        )
    except Exception as e:
        error_msg = str(e)
        # Include full traceback for debugging
        import traceback
        tb = traceback.format_exc()

        if "Authentication attempts exhausted" in error_msg:
            return (
                f"AUTH_FAILED: Could not authenticate with Amazon.\n"
                f"OTP code provided: {'yes' if otp_code else 'no'}\n"
                f"Possible causes:\n"
                f"1. Invalid username/password in environment variables\n"
                f"2. Amazon is blocking automated login (CAPTCHA)\n"
                f"3. 2FA is required - ASK THE USER for their current 6-digit OTP code\n"
                f"\nDebug info:\n{tb if debug else error_msg}"
            )
        return f"Login failed: {error_msg}\n\nTraceback:\n{tb if debug else ''}"


def order_to_dict(order) -> dict:
    """Convert an Order object to a serializable dictionary."""
    result = {
        "order_number": order.order_number,
        "order_placed_date": str(order.order_placed_date) if order.order_placed_date else None,
        "grand_total": str(order.grand_total) if order.grand_total is not None else None,
    }

    # Add optional fields if available
    optional_fields = [
        "subtotal", "shipping_total", "estimated_tax", "total_before_tax",
        "refund_total", "promotion_applied", "coupon_savings",
        "subscription_discount", "multibuy_discount", "amazon_discount",
        "reward_points", "gift_card", "payment_method", "payment_method_last_4"
    ]

    for field in optional_fields:
        value = getattr(order, field, None)
        if value is not None:
            result[field] = str(value)

    # Add recipient info if available
    if hasattr(order, "recipient") and order.recipient:
        result["recipient"] = {
            "name": getattr(order.recipient, "name", None),
            "address": getattr(order.recipient, "address", None),
        }

    # Add items if available
    if hasattr(order, "items") and order.items:
        result["items"] = [item_to_dict(item) for item in order.items]

    return result


def item_to_dict(item) -> dict:
    """Convert an Item object to a serializable dictionary."""
    return {
        "title": item.title,
        "price": str(item.price) if item.price is not None else None,
        "quantity": item.quantity,
        "link": item.link,
        "seller": getattr(item.seller, "name", None) if hasattr(item, "seller") and item.seller else None,
        "condition": getattr(item, "condition", None),
    }


def _handle_auth_error(e: Exception) -> str:
    """Return a helpful error message for auth failures."""
    error_msg = str(e)
    if "OTP_REQUIRED" in error_msg or isinstance(e, OTPRequiredError):
        return (
            "NOT_LOGGED_IN: You must call amazon_login first. "
            "ASK THE USER for their current 6-digit OTP code from their authenticator app, "
            "then call amazon_login with the otp_code parameter."
        )
    if "AMAZON_USERNAME" in error_msg or "AMAZON_PASSWORD" in error_msg:
        return f"CONFIG_ERROR: {error_msg}"
    if "Authentication attempts exhausted" in error_msg:
        return (
            "AUTH_FAILED: Call amazon_login first. If 2FA is enabled, "
            "ASK THE USER for their current 6-digit OTP code from their authenticator app."
        )
    return f"Error: {error_msg}"


@mcp.tool()
def amazon_get_order_history(
    year: Optional[int] = None,
    time_filter: Optional[str] = None,
    full_details: bool = False
) -> str:
    """
    Get Amazon order history. Requires amazon_login to be called first.

    Args:
        year: Specific year to get orders from (e.g., 2024). Defaults to current year.
        time_filter: Alternative to year - use "last30" for past 30 days or "months-3" for past 3 months.
        full_details: If True, fetch additional details for each order (slower but more complete).

    Returns:
        JSON string containing list of orders with their details.
    """
    def _fetch():
        client = get_orders_client()
        kwargs = {"full_details": full_details}

        if time_filter:
            kwargs["time_filter"] = time_filter
        elif year:
            kwargs["year"] = year
        else:
            kwargs["year"] = datetime.now().year

        get_orders_fn = getattr(client, "get_orders", None) or client.get_order_history
        return get_orders_fn(**kwargs)

    try:
        orders = _run_in_worker(_fetch)
    except Exception as e:
        return _handle_auth_error(e)

    result = [order_to_dict(order) for order in orders]

    return json.dumps(result, indent=2)


@mcp.tool()
def amazon_get_order(order_id: str) -> str:
    """
    Get details for a specific Amazon order. Requires amazon_login to be called first.

    Args:
        order_id: The Amazon order number (e.g., "111-1234567-1234567").

    Returns:
        JSON string containing the order details.
    """
    try:
        order = _run_in_worker(lambda: get_orders_client().get_order(order_id))
    except Exception as e:
        return _handle_auth_error(e)

    return json.dumps(order_to_dict(order), indent=2)


@mcp.tool()
def amazon_search_orders(
    search_term: str,
    year: Optional[int] = None,
    time_filter: Optional[str] = None
) -> str:
    """
    Search Amazon orders by item title. Requires amazon_login to be called first.

    Args:
        search_term: Text to search for in item titles (case-insensitive).
        year: Specific year to search in. Defaults to current year.
        time_filter: Alternative to year - use "last30" or "months-3".

    Returns:
        JSON string containing matching orders.
    """
    def _search():
        client = get_orders_client()
        kwargs = {"full_details": True}  # Need full details to search items

        if time_filter:
            kwargs["time_filter"] = time_filter
        elif year:
            kwargs["year"] = year
        else:
            kwargs["year"] = datetime.now().year

        get_orders_fn = getattr(client, "get_orders", None) or client.get_order_history
        return get_orders_fn(**kwargs)

    try:
        orders = _run_in_worker(_search)
    except Exception as e:
        return _handle_auth_error(e)

    search_lower = search_term.lower()
    matching_orders = []

    for order in orders:
        if hasattr(order, "items") and order.items:
            for item in order.items:
                if item.title and search_lower in item.title.lower():
                    matching_orders.append(order)
                    break

    result = [order_to_dict(order) for order in matching_orders]

    return json.dumps(result, indent=2)


def _slug(text: str, max_words: Optional[int] = None) -> str:
    words = re.findall(r"[a-z0-9]+", text.translate(UMLAUTS).lower())
    return "-".join(words[:max_words])


def _title_slug(order) -> str:
    """Short hint of what was ordered, from the first item's title."""
    title = next((item.title for item in (getattr(order, "items", None) or []) if item.title), "")
    return _slug(title, max_words=3) or "order"


class _PdfRenderer:
    """Lazy, reusable Playwright Chromium renderer for batch HTML-to-PDF conversion."""

    def __init__(self) -> None:
        self._playwright = None
        self._browser = None

    def _ensure_browser(self):
        if self._browser is not None:
            return self._browser
        from playwright.sync_api import sync_playwright

        launch_kwargs: dict[str, Any] = {}
        for candidate in (
            os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
            "/usr/bin/google-chrome-stable",
            "/usr/bin/google-chrome",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
        ):
            if candidate and Path(candidate).exists():
                launch_kwargs["executable_path"] = candidate
                break

        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(**launch_kwargs)
        return self._browser

    def render(self, html: str, base_url: str, path: Path) -> None:
        if re.search(r"<head(\s[^>]*)?>", html, flags=re.IGNORECASE):
            html = re.sub(
                r"<head(\s[^>]*)?>",
                rf'<head\1><base href="{base_url.rstrip("/")}/">',
                html,
                count=1,
                flags=re.IGNORECASE,
            )
        else:
            html = f'<head><base href="{base_url.rstrip("/")}/"></head>{html}'

        browser = self._ensure_browser()
        page = browser.new_page()
        try:
            try:
                page.set_content(html, wait_until="load", timeout=15000)
            except Exception:
                page.set_content(html, wait_until="domcontentloaded", timeout=15000)
            page.pdf(path=str(path), format="A4", print_background=True)
        finally:
            page.close()

    def close(self) -> None:
        if self._browser is not None:
            try:
                self._browser.close()
            finally:
                self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            finally:
                self._playwright = None


def _save_invoices_for_order(
    client: AmazonOrders,
    order,
    output_dir: Path,
    renderer: Optional[_PdfRenderer] = None,
) -> dict:
    date = order.order_placed_date.isoformat() if order.order_placed_date else "unknown"
    stem = f"{date}_{order.order_number}_{_title_slug(order)}"
    result: dict[str, Any] = {"order_number": order.order_number, "saved": [], "existing": []}

    invoices = client.get_invoices(order.order_number)
    pdf_invoices = [inv for inv in invoices if inv.format == "pdf" and inv.link]

    if pdf_invoices:
        used_names: set[str] = set()
        for index, inv in enumerate(pdf_invoices, start=1):
            base_name = _slug(inv.name or "") or ("credit-note" if inv.is_credit_note else "invoice")
            name = base_name if base_name not in used_names else f"{base_name}-{index}"
            used_names.add(name)
            path = output_dir / f"{stem}_{name}.pdf"
            if path.exists():
                result["existing"].append(str(path))
                continue
            content = client.download_invoice(inv)
            if not content.startswith(b"%PDF"):
                raise ValueError(f"Invoice {inv.name} for {order.order_number} did not return a PDF")
            path.write_bytes(content)
            result["saved"].append(str(path))
        return result

    # Fallback when seller/region has no direct invoice PDF (typical on amazon.com and digital orders):
    # download Amazon's Printable Order Summary HTML and print it to PDF via Playwright.
    path = output_dir / f"{stem}_order-summary.pdf"
    if path.exists():
        result["existing"].append(str(path))
        return result

    html_invoice = next((inv for inv in invoices if inv.format == "html" and inv.link), None)
    if html_invoice is not None:
        html_bytes = client.download_invoice(html_invoice)
        html_text = html_bytes.decode("utf-8", errors="replace")
    else:
        summary_url = f"{client.config.constants.ORDER_INVOICE_URL}?orderID={order.order_number}"
        summary_resp = client.amazon_session.get(summary_url)
        html_text = summary_resp.response.text

    owns_renderer = renderer is None
    active_renderer = renderer or _PdfRenderer()
    try:
        active_renderer.render(html_text, client.config.constants.BASE_URL, path)
    finally:
        if owns_renderer:
            active_renderer.close()

    result["saved"].append(str(path))
    result["note"] = "No seller invoice PDF available; rendered printable order summary to PDF."
    return result


@mcp.tool()
def amazon_download_invoices(
    order_id: Optional[str] = None,
    order_ids: Optional[list[str]] = None,
    year: Optional[int] = None,
    time_filter: Optional[str] = None,
    output_dir: Optional[str] = None,
) -> str:
    """
    Download invoice PDFs (and credit notes) for Amazon orders. Requires amazon_login to be called first.

    For orders without a seller-issued invoice PDF (typical on amazon.com and digital orders), renders
    Amazon's Printable Order Summary to PDF via Playwright Chromium (reusing one browser instance per call).
    Files are named `<date>_<order_number>_<item_hint>_<doc_type>.pdf`; existing files are skipped.

    Args:
        order_id: A single Amazon order number.
        order_ids: A list of specific Amazon order numbers to download in one batch.
        year: Year to download invoices for (e.g., 2026). Defaults to current year when no order_id(s) or time_filter given.
        time_filter: Alternative to year - use "last30" for past 30 days or "months-3" for past 3 months.
        output_dir: Target directory for PDFs. Defaults to ~/Downloads/amazon-invoices.

    Returns:
        JSON string listing saved, existing, and failed files per order.
    """
    def _download():
        client = get_orders_client()
        requested_ids: list[str] = []
        if order_id:
            requested_ids.append(order_id)
        if order_ids:
            requested_ids.extend(order_ids)

        if requested_ids:
            orders = [client.get_order(oid) for oid in dict.fromkeys(requested_ids)]
        else:
            kwargs: dict[str, Any] = {}
            if time_filter:
                kwargs["time_filter"] = time_filter
            else:
                kwargs["year"] = year or datetime.now().year
            get_orders_fn = getattr(client, "get_orders", None) or client.get_order_history
            orders = get_orders_fn(**kwargs)

        target = Path(output_dir).expanduser() if output_dir else DEFAULT_INVOICE_DIR
        target.mkdir(parents=True, exist_ok=True)

        results = []
        renderer = _PdfRenderer()
        try:
            for order in orders:
                try:
                    results.append(_save_invoices_for_order(client, order, target, renderer=renderer))
                except Exception as e:
                    results.append({"order_number": order.order_number, "error": str(e)})
        finally:
            renderer.close()
        return {"output_dir": str(target), "orders": results}

    try:
        payload = _run_in_worker(_download)
    except Exception as e:
        return _handle_auth_error(e)

    return json.dumps(payload, indent=2, ensure_ascii=False)


def main():
    """Run the MCP server."""
    mcp.run()


if __name__ == "__main__":
    main()
