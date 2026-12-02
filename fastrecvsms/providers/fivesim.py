import httpx

from fastrecvsms.exceptions import (
    AuthenticationError,
    InsufficientBalance,
    NoNumbersAvailable,
    OrderNotFound,
    ProviderError,
)
from fastrecvsms.models import Balance, Order, OrderStatus, ServiceInfo
from fastrecvsms.providers.base import SMSProvider

_STATUS_MAP = {
    "PENDING": OrderStatus.PENDING,
    "RECEIVED": OrderStatus.RECEIVED,
    "CANCELED": OrderStatus.CANCELED,
    "TIMEOUT": OrderStatus.TIMEOUT,
    "FINISHED": OrderStatus.FINISHED,
    "BANNED": OrderStatus.BANNED,
}


class FiveSimProvider(SMSProvider):
    name = "5sim"

    def __init__(self, api_key: str):
        self._client = httpx.Client(
            base_url="https://5sim.net/v1",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            },
            timeout=30.0,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "FiveSimProvider":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def get_balance(self) -> Balance:
        resp = self._client.get("/user/profile")
        self._check_auth(resp)
        resp.raise_for_status()
        data = resp.json()
        return Balance(
            amount=data.get("balance", 0),
            currency="RUB",
            provider=self.name,
        )

    def get_services(self, country: str = "any") -> list[ServiceInfo]:
        resp = self._client.get(f"/guest/products/{country}/any")
        resp.raise_for_status()
        data = resp.json()
        results = []
        for svc_name, svc_data in data.items():
            if not isinstance(svc_data, dict):
                continue
            qty = svc_data.get("Qty", svc_data.get("qty", 0))
            price = svc_data.get("Price", svc_data.get("price", 0))
            if qty > 0:
                results.append(
                    ServiceInfo(
                        name=svc_name,
                        quantity=int(qty),
                        price=float(price),
                        country=country,
                    )
                )
        return sorted(results, key=lambda s: s.name)

    def _pick_best_operators(self, service: str, country: str) -> list[str]:
        """Consulta /guest/prices para priorizar operadoras com estoque e taxa de entrega positiva."""
        try:
            resp = self._client.get(
                "/guest/prices",
                params={"country": country, "product": service},
                timeout=5.0,
            )
            if resp.status_code != 200:
                return ["any"]
            payload = resp.json()
            country_map = payload.get(country, {}) if isinstance(payload, dict) else {}
            prod_map = country_map.get(service, {}) if isinstance(country_map, dict) else {}
            candidates = []
            for op_name, stats in prod_map.items():
                if not isinstance(stats, dict):
                    continue
                cnt = int(stats.get("count", 0) or 0)
                if cnt <= 0:
                    continue
                rate = float(stats.get("rate") or stats.get("rate24") or stats.get("rate72") or 0.0)
                cost = float(stats.get("cost") or 0.0)
                candidates.append((rate > 0, rate, -cost, cnt, op_name))
            if not candidates:
                return ["any"]
            candidates.sort(reverse=True)
            ordered = [c[4] for c in candidates[:2]]
            if "any" not in ordered:
                ordered.append("any")
            return ordered
        except Exception:
            return ["any"]

    def _raise_if_text_error(self, resp: httpx.Response, service: str, country: str) -> None:
        text = resp.text.strip()
        low = text.lower()
        if "no free phones" in low or "no product" in low:
            raise NoNumbersAvailable(f"No numbers available for {service} in {country}")
        if "not enough" in low or "balance" in low:
            raise InsufficientBalance("Insufficient account balance")
        if resp.status_code != 200:
            raise ProviderError(f"HTTP {resp.status_code}: {text}")
        if not text.startswith("{"):
            raise ProviderError(f"Unexpected response: {text}")

    def buy_number(
        self, service: str, country: str = "any", operator: str = "any"
    ) -> Order:
        operators = (
            self._pick_best_operators(service, country)
            if operator == "any" and country != "any"
            else [operator]
        )
        last_no_num: Exception | None = None
        for op in operators:
            resp = self._client.get(f"/user/buy/activation/{country}/{op}/{service}")
            self._check_auth(resp)
            try:
                self._raise_if_text_error(resp, service, country)
            except NoNumbersAvailable as exc:
                last_no_num = exc
                continue
            data = resp.json()
            return Order(
                id=data["id"],
                phone=data.get("phone", ""),
                country=data.get("country", country),
                service=service,
                price=float(data.get("price", 0)),
                status=OrderStatus.PENDING,
                provider=self.name,
                created_at=data.get("created_at"),
            )
        if last_no_num is not None:
            raise last_no_num
        raise NoNumbersAvailable(f"No numbers available for {service} in {country}")

    def check_order(self, order_id: int | str) -> Order:
        resp = self._client.get(f"/user/check/{order_id}")
        self._check_auth(resp)

        if resp.status_code == 404:
            raise OrderNotFound(f"Order {order_id} not found")

        resp.raise_for_status()
        data = resp.json()

        sms_code = None
        sms_text = None
        sms_data = data.get("sms")
        if isinstance(sms_data, list) and len(sms_data) > 0:
            latest = sms_data[-1]
            sms_code = latest.get("code", "") or ""
            sms_text = latest.get("text", "") or ""
        elif isinstance(sms_data, dict):
            sms_code = sms_data.get("code", "") or ""
            sms_text = sms_data.get("text", "") or ""

        raw_status = str(data.get("status", "PENDING")).upper()
        status = _STATUS_MAP.get(raw_status, OrderStatus.PENDING)

        return Order(
            id=int(data.get("id", order_id)),
            phone=data.get("phone", ""),
            country=data.get("country", ""),
            service=data.get("product", ""),
            price=float(data.get("price", 0)),
            status=status,
            sms_code=sms_code,
            sms_text=sms_text,
            provider=self.name,
            created_at=data.get("created_at"),
        )

    def cancel_order(self, order_id: int | str) -> bool:
        resp = self._client.get(f"/user/cancel/{order_id}")
        self._check_auth(resp)
        if resp.status_code != 200:
            return False
        try:
            data = resp.json()
            return str(data.get("status", "")).upper() in ("CANCELED", "CANCELLED")
        except Exception:
            return True

    def finish_order(self, order_id: int | str) -> bool:
        resp = self._client.get(f"/user/finish/{order_id}")
        self._check_auth(resp)
        return resp.status_code == 200

    def _check_auth(self, resp: httpx.Response):
        if resp.status_code == 401:
            raise AuthenticationError("Invalid 5sim API key")
